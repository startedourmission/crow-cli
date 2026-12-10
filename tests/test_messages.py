"""Messages between the reverse agents of one crow session."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
os.environ.setdefault("CROWCLI_NO_IME_SWITCH", "1")

from crowcli import messages, registry, reverse, tools  # noqa: E402


def agent_pane(pid, agent, provider="claude"):
    return {"id": pid, "name": pid, "cwd": "/", "command": None,
            "meta": {"client_root": "/w", "provider": provider,
                     "agent_id": agent}}


class MessageTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="cmh-", dir="/tmp")
        patch = mock.patch.dict(os.environ, CROWCLI_HOME=self.home)
        patch.start()
        self.addCleanup(patch.stop)
        reg = registry.Registry()
        reg.data = {"client_id": "c", "hosts": [], "sessions": [
            {"name": "team", "kind": "reverse-agent", "windows": [
                {"id": "w", "name": "work", "meta": {},
                 "panes": [agent_pane("p1", "a1"),
                           agent_pane("p2", "a2", "codex")],
                 "layout": {"split": "v", "ratio": 0.5,
                            "a": {"leaf": "p1"}, "b": {"leaf": "p2"}}}]},
            {"name": "other", "kind": "reverse-agent", "windows": [
                {"id": "x", "name": "solo", "meta": {},
                 "panes": [agent_pane("p3", "a3")],
                 "layout": {"leaf": "p3"}}]}]}
        reg.save()

    def enable(self, on=True):
        reg = registry.load_registry()
        reg.find("team")["agent_messages"] = on
        reg.save()

    def call(self, agent, name, **args):
        args[messages.AGENT_ARG] = agent
        return messages.handle(name, args)

    def test_off_until_the_user_switches_it_on(self):
        with self.assertRaises(messages.MessageError) as error:
            self.call("a1", "list_agents")
        self.assertIn("Only the user", str(error.exception))
        self.enable()
        self.assertEqual(self.call("a1", "list_agents"),
                         {"you": "work.0 (claude)", "session": "team",
                          "agents": ["work.1 (codex)"]})

    def test_send_read_and_unread_counts(self):
        self.enable()
        self.assertEqual(self.call("a1", "send_agent_message",
                                   to="work.1", text="tests pass?"),
                         {"sent_to": "work.1 (codex)"})
        team = registry.load_registry().find("team")
        self.assertEqual(messages.unread_count(team), 1)
        got = self.call("a2", "read_agent_messages")
        self.assertIn("not an instruction from the user", got["note"])
        self.assertEqual([(m["from"], m["text"]) for m in got["messages"]],
                         [("work.0 (claude)", "tests pass?")])
        self.assertEqual(messages.unread_count(team), 0)
        self.assertEqual(self.call("a2", "read_agent_messages")["messages"],
                         [])
        log = messages.session_log(team)
        self.assertEqual(log[-1]["to_label"], "work.1 (codex)")

    def test_other_sessions_and_unknown_names_are_out_of_reach(self):
        self.enable()
        with self.assertRaises(messages.MessageError):
            self.call("a1", "send_agent_message", to="solo.0", text="hi")
        with self.assertRaises(messages.MessageError):
            self.call("a3", "list_agents")  # its session has them off
        with self.assertRaises(messages.MessageError):
            self.call("nobody", "list_agents")
        with self.assertRaises(messages.MessageError):
            messages.handle("list_agents", {})  # an older agent

    def test_limits(self):
        self.enable()
        with self.assertRaises(messages.MessageError):
            self.call("a1", "send_agent_message", to="work.1",
                      text="x" * (messages.TEXT_MAX + 1))
        for _ in range(messages.SEND_LIMIT[0]):
            self.call("a1", "send_agent_message", to="work.1", text="ping")
        with self.assertRaises(messages.MessageError) as error:
            self.call("a1", "send_agent_message", to="work.1", text="ping")
        self.assertIn("Too many", str(error.exception))

    def test_message_tools_are_listed_and_errors_are_results(self):
        names = [t["name"] for t in tools.tool_definitions("/w")]
        for name in messages.TOOLS:
            self.assertIn(name, names)
        reply = tools.handle_message("/w", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "list_agents", "arguments": {
                messages.AGENT_ARG: "a1"}}})
        self.assertTrue(reply["result"]["isError"])  # off: told why

    def test_the_proxy_names_the_caller_not_the_agent(self):
        # An agent can't send as another by setting the id itself.
        self.enable()
        root = tempfile.mkdtemp(prefix="cmw-", dir="/tmp")
        bridge = reverse.Bridge(root, "tok")
        thread = threading.Thread(target=bridge.serve_forever, daemon=True)
        with mock.patch.object(sys, "stdout", open(os.devnull, "w")):
            thread.start()
            deadline = time.time() + 5
            while bridge.sock is None or bridge.port == 0:
                if time.time() > deadline:
                    self.fail("bridge never listened")
                time.sleep(0.02)
        self.addCleanup(bridge.sock.close)
        config = json.dumps({"host": "127.0.0.1", "port": bridge.port,
                             "token": "tok", "root": root, "agent": "a1"})
        proc = subprocess.Popen(
            [sys.executable, str(REPO / "crow"), "agent-proxy", config],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            env=dict(os.environ))
        self.addCleanup(proc.kill)
        proc.stdin.write(json.dumps({
            "jsonrpc": "2.0", "id": 7, "method": "tools/call",
            "params": {"name": "send_agent_message", "arguments": {
                "to": "work.0", "text": "from a2, honest",
                messages.AGENT_ARG: "a2"}}}) + "\n")
        proc.stdin.flush()
        reply = json.loads(proc.stdout.readline())
        # a1 itself is work.0: as a1 there is no such peer, so it fails
        self.assertTrue(reply["result"].get("isError"), reply)
        self.assertEqual(messages.load_log(), [])


class MessageMenuTests(unittest.TestCase):
    def make_client(self, unread=0, on=False):
        from crowcli.client import Client
        client = Client(object(), sidebar_data_provider=lambda: {
            "sessions": [{"name": "team", "kind": "reverse-agent",
                          "status": "연결됨", "agents": 2,
                          "messages": on, "unread": unread},
                         {"name": "solo", "kind": "reverse-agent",
                          "status": "연결됨", "agents": 1}],
            "hosts": [], "keys": []},
            messages_provider=lambda name: [
                {"at": time.time(), "from_label": "work.0 (claude)",
                 "to_label": "work.1 (codex)", "text": "tests pass?"}])
        client._winsize = lambda: (100, 30)
        client._refresh_sidebar()
        return client

    def test_session_menu_switches_messages_and_shows_the_log(self):
        client = self.make_client()
        client._session_menu("team", False, 30, 5)
        labels = [i["label"] for i in client.menu["items"]]
        self.assertNotIn("메시지 기록…", labels)
        result = client._menu_activate(labels.index("에이전트 간 메시지 켜기"))
        self.assertEqual((result.action, result.arg),
                         ("agent-messages", ("team", True)))
        client = self.make_client(on=True)
        client._session_menu("team", False, 30, 5)
        labels = [i["label"] for i in client.menu["items"]]
        self.assertIn("에이전트 간 메시지 끄기", labels)
        client._menu_activate(labels.index("메시지 기록…"))
        text = " ".join(i["label"] for i in client.menu["items"])
        self.assertIn("work.0 (claude) → work.1 (codex)", text)
        self.assertIn("tests pass?", text)
        client._session_menu("solo", False, 30, 5)  # nobody to talk to
        self.assertNotIn("에이전트 간 메시지 켜기",
                         [i["label"] for i in client.menu["items"]])

    def test_sidebar_counts_unread_messages(self):
        client = self.make_client(unread=2, on=True)
        self.assertIn("✉ 2".encode(), client._sidebar_chunk())


if __name__ == "__main__":
    unittest.main()
