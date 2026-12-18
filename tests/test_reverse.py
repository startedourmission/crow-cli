"""Reverse agent: the agent runs in a sandboxed "server" home, but its
crow_client tool calls write only into the client workspace; the guard
denies server-side tools; the proxy survives a bridge restart for reads.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

REPO = Path(__file__).resolve().parents[1]
CROW = str(REPO / "crow")
sys.path.insert(0, str(REPO))

from crowcli import reverse, tools  # noqa: E402


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.TemporaryDirectory(prefix="ccw-", dir="/tmp")

    def tearDown(self):
        self.ws.cleanup()

    def test_tools_are_sandboxed_to_client_root(self):
        info = tools.run_tool(self.ws.name, "workspace_info", {})
        self.assertEqual(info["root"], os.path.realpath(self.ws.name))
        tools.run_tool(self.ws.name, "write_file",
                       {"path": "a.txt", "text": "hello"})
        self.assertEqual(tools.run_tool(
            self.ws.name, "read_file", {"path": "a.txt"})["text"], "hello")
        with self.assertRaises(ValueError):
            tools.run_tool(self.ws.name, "read_file",
                           {"path": "../outside.txt"})
        with self.assertRaises(ValueError):
            tools.run_tool(self.ws.name, "write_file",
                           {"path": "a.txt", "text": "overwrite"})
        edited = tools.run_tool(self.ws.name, "edit_file",
                                {"path": "a.txt", "old_text": "hell",
                                 "new_text": "HELL"})
        self.assertTrue(edited["written"])

    def test_guard_only_allows_crow_client(self):
        import io
        for name, allowed in [("mcp__crow_client__shell", True),
                              ("Read", False), ("Bash", False),
                              ("TodoWrite", True)]:
            old = sys.stdin
            sys.stdin = io.StringIO(json.dumps({"tool_name": name}))
            try:
                decision = reverse.guard()["hookSpecificOutput"][
                    "permissionDecision"]
            finally:
                sys.stdin = old
            self.assertEqual(decision, "allow" if allowed else "deny", name)


class ReverseLocalTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory(prefix="cch-", dir="/tmp")
        self.root = tempfile.TemporaryDirectory(prefix="ccr-", dir="/tmp")
        self.ws = tempfile.TemporaryDirectory(prefix="ccw-", dir="/tmp")
        self.env = dict(os.environ, CROWCLI_HOME=self.home.name,
                        CROWCLI_SESSION_ROOT=self.root.name,
                        SHELL="/bin/sh", TERM="xterm-256color")

    def tearDown(self):
        subprocess.run([CROW, "kill-session", "-t", "rag"], env=self.env,
                       capture_output=True, timeout=30)
        for bridge in Path(self.home.name).glob("bridges/*.json"):
            try:
                state = json.loads(bridge.read_text())
                os.kill(state["pid"], 15)
            except (ValueError, KeyError, OSError):
                pass
        self.home.cleanup()
        self.root.cleanup()
        self.ws.cleanup()

    def cli(self, *args, **kwargs):
        return subprocess.run([CROW] + list(args), env=self.env,
                              capture_output=True, text=True, timeout=60,
                              **kwargs)

    def test_fake_agent_writes_only_to_client_workspace(self):
        result = self.cli("reverse-agent", "--local", "--provider", "fake",
                          "--dir", self.ws.name, "-s", "rag", "-d")
        self.assertEqual(result.returncode, 0, result.stderr)
        target = Path(self.ws.name) / "reverse-agent-was-here.txt"
        deadline = time.time() + 15
        while not target.exists() and time.time() < deadline:
            time.sleep(0.1)
        self.assertTrue(target.exists(),
                        "agent tool call never reached the client")
        self.assertIn("client", target.read_text())
        # Nothing was written into the sandboxed server workspace.
        server_side = list(Path(self.home.name).rglob(
            "reverse-agent-was-here.txt"))
        self.assertEqual(server_side, [])
        # The agent's PTY session is persistent and captures its output.
        listing = self.cli("ls").stdout
        self.assertIn("rag", listing)
        self.assertIn("running", listing)
        capture = self.cli("capture", "-t", "rag").stdout
        self.assertIn("client workspace is", capture)

    def wait_capture(self, target, text):
        deadline = time.time() + 15
        while time.time() < deadline:
            if text in self.cli("capture", "-t", target).stdout:
                return True
            time.sleep(0.2)
        return False

    def test_split_and_new_window_start_another_agent(self):
        result = self.cli("reverse-agent", "--local", "--provider", "fake",
                          "--dir", self.ws.name, "-s", "rag", "-d")
        self.assertEqual(result.returncode, 0, result.stderr)
        split = self.cli("split-window", "-t", "rag")
        self.assertEqual(split.returncode, 0, split.stderr)
        self.assertIn("(agent)", split.stdout)
        self.assertTrue(self.wait_capture("rag:0.1", "client workspace is"),
                        "split pane did not start the agent")
        new = self.cli("new-window", "-t", "rag")
        self.assertEqual(new.returncode, 0, new.stderr)
        self.assertEqual(new.stdout.strip(), "rag:fake-2")
        self.assertTrue(self.wait_capture("rag:1", "client workspace is"),
                        "new window did not start the agent")
        state = json.loads(
            (Path(self.home.name) / "state.json").read_text())
        session = state["sessions"][0]
        panes = [p for w in session["windows"] for p in w["panes"]]
        self.assertEqual(len(panes), 3)
        for pane in panes:
            self.assertEqual(pane["meta"]["provider"], "fake")
            self.assertEqual(pane["meta"]["client_root"],
                             os.path.realpath(self.ws.name))
        # Each agent got its own launch, not a copy of the first one's.
        self.assertEqual(len(set(p["command"] for p in panes)), 3)
        refused = self.cli("split-window", "-t", "rag", "--", "vi")
        self.assertNotEqual(refused.returncode, 0)

    def test_new_panes_follow_the_pane_they_come_from(self):
        from crowcli.cli import pane_kind, pane_clone
        win = {"meta": {}}
        reverse_pane = {"meta": {"provider": "claude", "client_root": "/w",
                                 "remote_host": "me@h"}}
        ssh_pane = {"command": "ssh me@h", "meta": {
            "ssh_host": "me@h", "ssh_host_name": "h"}}
        shell = {"meta": {}}
        self.assertEqual(pane_kind(win, reverse_pane), "reverse")
        self.assertEqual(pane_kind(win, ssh_pane), "ssh")
        self.assertEqual(pane_kind(win, shell), "local")
        # a reverse window whose panes keep their meta on the window
        self.assertEqual(pane_kind(reverse_pane, shell), "reverse")
        self.assertEqual(pane_clone(win, ssh_pane),
                         ("ssh me@h", ssh_pane["meta"]))
        self.assertEqual(pane_clone(win, ssh_pane, "vi"), ("vi", {}))
        self.assertEqual(pane_clone(win, shell), (None, {}))

    def test_split_from_a_reverse_pane_in_a_local_session(self):
        result = self.cli("new", "-d", "-s", "rag", "-c",
                          self.ws.name)
        self.assertEqual(result.returncode, 0, result.stderr)
        from unittest import mock
        from crowcli import cli, registry
        with mock.patch.dict(os.environ, self.env):
            def add(reg):
                session = reg.find("rag")
                win = session["windows"][0]
                target = registry.active_pane(win)
                target["meta"] = {"provider": "fake",
                                  "client_root": os.path.realpath(
                                      self.ws.name),
                                  "server_home": self.home.name}
            cli.with_registry(add)
        split = self.cli("split-window", "-t", "rag")
        self.assertEqual(split.returncode, 0, split.stderr)
        self.assertIn("(agent)", split.stdout)
        self.assertTrue(self.wait_capture("rag:0.1", "client workspace is"),
                        "split from a reverse pane did not start the agent")

    def test_session_where_names_host_agent_and_folder(self):
        from crowcli.cli import session_where
        remote = {"kind": "reverse-agent", "windows": [{"meta": {
            "provider": "claude", "client_root": "/w",
            "remote_host": "me@h", "remote_host_name": "mac"}}]}
        self.assertEqual(session_where(remote, {}),
                         {"provider": "claude", "folder": "/w",
                          "host": ("mac", "me@h")})
        local = {"kind": "reverse-agent-local", "windows": [{"meta": {
            "provider": "fake", "client_root": "/w"}}]}
        self.assertIsNone(session_where(local, {})["host"])
        ssh = {"kind": "ssh", "windows": [{"meta": {"ssh_host": "u@b"}}]}
        self.assertEqual(session_where(ssh, {}), {"host": ("u@b", "u@b")})
        self.assertEqual(session_where({"kind": "local", "windows": []}, {}),
                         {})

    def test_change_provider_restarts_agent_with_another_one(self):
        from unittest import mock
        from crowcli import cli
        started, stopped = [], []
        meta = {"client_root": os.path.realpath(self.ws.name),
                "provider": "claude", "remote_host": "me@box",
                "bridge_remote_port": 50001, "session_id": "old-chat"}
        window = {"meta": dict(meta), "layout": {"leaf": "p"},
                  "panes": [{"id": "p", "meta": dict(meta)}]}

        class Reg(object):
            data = {"client_id": "c"}
        with mock.patch.object(cli, "start_reverse_pane",
                               lambda win, pane, cid: started.append(
                                   dict(pane["meta"]))), \
                mock.patch.object(cli, "stop_pane",
                                  lambda win, pane: stopped.append(
                                      pane["id"])):
            pane = cli.change_reverse_folder(Reg(), window, "p",
                                             provider="codex")
            self.assertIsNone(cli.change_reverse_folder(
                Reg(), window, pane["id"], provider="codex"))  # no-op
            with self.assertRaises(ValueError):
                cli.change_reverse_folder(Reg(), window, pane["id"],
                                          provider="nope")
        self.assertEqual(started[0]["provider"], "codex")
        self.assertNotIn("session_id", started[0])  # a new conversation
        self.assertEqual(started[0]["client_root"], meta["client_root"])
        self.assertEqual(started[0]["bridge_remote_port"], 50001)  # same
        self.assertEqual(stopped, ["p"])
        self.assertNotEqual(pane["id"], "p")
        self.assertEqual(window["layout"], {"leaf": pane["id"]})
        self.assertEqual(window["meta"]["provider"], "codex")

    def test_change_folder_restarts_agent_in_new_folder(self):
        from unittest import mock
        from crowcli import cli, registry
        result = self.cli("reverse-agent", "--local", "--provider", "fake",
                          "--dir", self.ws.name, "-s", "rag", "-d")
        self.assertEqual(result.returncode, 0, result.stderr)
        other = tempfile.TemporaryDirectory(prefix="ccw2-", dir="/tmp")
        self.addCleanup(other.cleanup)
        with mock.patch.dict(os.environ, self.env):
            old = registry.active_pane(registry.load_registry().find("rag")
                                       ["windows"][0])

            def move(reg, root=other.name):
                win = reg.find("rag")["windows"][0]
                return cli.change_reverse_folder(reg, win, old["id"], root)
            pane = cli.with_registry(move)
            win = registry.load_registry().find("rag")["windows"][0]
        root = os.path.realpath(other.name)
        self.assertNotEqual(pane["id"], old["id"])
        self.assertEqual([p["id"] for p in win["panes"]], [pane["id"]])
        self.assertEqual(win["layout"], {"leaf": pane["id"]})
        self.assertEqual(win["panes"][0]["meta"]["client_root"], root)
        self.assertEqual(win["meta"]["client_root"], root)
        target = Path(root) / "reverse-agent-was-here.txt"
        deadline = time.time() + 15
        while not target.exists() and time.time() < deadline:
            time.sleep(0.1)
        self.assertTrue(target.exists(), "new agent never reached folder")
        self.assertTrue(self.wait_capture("rag", "client workspace is "
                                          + root))
        # Same folder again is a no-op; a missing folder is refused.
        with mock.patch.dict(os.environ, self.env):
            self.assertIsNone(cli.with_registry(
                lambda reg: cli.change_reverse_folder(
                    reg, reg.find("rag")["windows"][0], pane["id"], root)))
            with self.assertRaises(ValueError):
                cli.with_registry(lambda reg: cli.change_reverse_folder(
                    reg, reg.find("rag")["windows"][0], pane["id"],
                    root + "/nope"))

    def test_prefix_split_while_attached_keeps_the_session(self):
        import pty
        import select
        import struct
        import termios
        import fcntl
        result = self.cli("reverse-agent", "--local", "--provider", "fake",
                          "--dir", self.ws.name, "-s", "rag", "-d")
        self.assertEqual(result.returncode, 0, result.stderr)
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ,
                    struct.pack("HHHH", 24, 100, 0, 0))
        proc = subprocess.Popen([CROW, "attach", "-t", "rag"], stdin=slave,
                                stdout=slave, stderr=slave, env=self.env)
        os.close(slave)
        out = b""

        def drain(wait):
            nonlocal out
            end = time.time() + wait
            while time.time() < end:
                if select.select([master], [], [], 0.05)[0]:
                    try:
                        out += os.read(master, 65536)
                    except OSError:
                        break
        drain(2.0)
        for data, wait in [(b"\x02%", 4.0), (b"\x02c", 4.0),
                           (b"\x02d", 2.0)]:
            os.write(master, data)
            drain(wait)
        proc.wait(timeout=10)
        os.close(master)
        self.assertEqual(proc.returncode, 0, out[-600:])
        self.assertIn("리버스 에이전트(fake) 시작 중".encode(), out)
        self.assertIn(b"detached from rag", out)
        state = json.loads(
            (Path(self.home.name) / "state.json").read_text())
        windows = state["sessions"][0]["windows"]
        self.assertEqual([len(w["panes"]) for w in windows], [2, 1])
        self.assertIn("client workspace is",
                      self.cli("capture", "-t", "rag:0.1").stdout)


class ProxyReconnectTests(unittest.TestCase):
    """Reads replay across a bridge restart; the agent never reconnects."""

    def setUp(self):
        self.ws = tempfile.TemporaryDirectory(prefix="ccw-", dir="/tmp")
        Path(self.ws.name, "note.txt").write_text("from-client")
        self.token = "test-token"
        self.port = 18777
        self.bridge = None
        self.proxy = None
        self.start_bridge()
        config = json.dumps({"host": "127.0.0.1", "port": self.port,
                             "token": self.token})
        self.proxy = subprocess.Popen(
            [CROW, "agent-proxy", config], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, text=True, bufsize=1,
            env=dict(os.environ))
        self.counter = 0

    def start_bridge(self):
        self.bridge = subprocess.Popen(
            [CROW, "agent-bridge", "--root", self.ws.name,
             "--token", self.token, "--port", str(self.port)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, env=dict(os.environ))
        self.bridge.stdout.readline()

    def tearDown(self):
        for proc in (self.proxy, self.bridge):
            if proc and proc.poll() is None:
                proc.terminate()
        self.ws.cleanup()

    def call(self, name, arguments=None):
        self.counter += 1
        self.proxy.stdin.write(json.dumps({
            "jsonrpc": "2.0", "id": self.counter, "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}}}) + "\n")
        self.proxy.stdin.flush()
        return json.loads(self.proxy.stdout.readline())

    def test_read_replays_after_bridge_restart(self):
        first = self.call("read_file", {"path": "note.txt"})
        self.assertIn("from-client",
                      first["result"]["content"][0]["text"])
        self.bridge.terminate()
        self.bridge.wait(timeout=5)
        # Sent while the bridge is down: queued, then replayed (read-only).
        import threading
        result = {}
        worker = threading.Thread(
            target=lambda: result.update(
                self.call("read_file", {"path": "note.txt"})))
        worker.start()
        time.sleep(0.5)
        self.start_bridge()
        worker.join(timeout=20)
        self.assertFalse(worker.is_alive())
        self.assertIn("from-client",
                      result["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()


class RemotePathTests(unittest.TestCase):
    def test_remote_quote_keeps_tilde_expandable(self):
        from crowcli.cli import _remote_quote
        self.assertEqual(_remote_quote("~/.crow-cli/bin/crow-session"),
                         "$HOME/.crow-cli/bin/crow-session")
        self.assertEqual(_remote_quote("~"), "$HOME")
        self.assertEqual(_remote_quote("a b"), "'a b'")

    def test_find_provider_beyond_minimal_ssh_path(self):
        bindir = tempfile.mkdtemp(prefix="ccb-", dir="/tmp")
        tool = Path(bindir) / "claude"
        tool.write_text("#!/bin/sh\n")
        tool.chmod(0o755)
        old_dirs, old_path = reverse.EXTRA_PATH_DIRS, os.environ.get("PATH")
        reverse.EXTRA_PATH_DIRS = [bindir]
        os.environ["PATH"] = "/usr/bin:/bin"
        try:
            self.assertEqual(reverse._find_provider("claude"), str(tool))
        finally:
            reverse.EXTRA_PATH_DIRS = old_dirs
            if old_path is not None:
                os.environ["PATH"] = old_path

    def test_claude_folder_trust_is_preaccepted(self):
        import json
        config = Path(tempfile.mkdtemp(prefix="cct-", dir="/tmp")) / "c.json"
        config.write_text(json.dumps({"projects": {"/other": {"x": 1}},
                                      "userID": "keep"}))
        self.assertTrue(reverse.trust_claude_workspace("/ws", str(config)))
        data = json.loads(config.read_text())
        self.assertTrue(data["projects"]["/ws"]["hasTrustDialogAccepted"])
        self.assertEqual(data["projects"]["/other"], {"x": 1})
        self.assertEqual(data["userID"], "keep")
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        config.write_text("{broken")
        self.assertFalse(reverse.trust_claude_workspace("/ws", str(config)))
        self.assertEqual(config.read_text(), "{broken")  # never clobbered

    def test_reverse_session_names_and_reuse(self):
        from crowcli import cli

        class Reg(object):
            def __init__(self, sessions):
                self.data = {"sessions": sessions}

            def find(self, name):
                return next((s for s in self.data["sessions"]
                             if s["name"] == name), None)
        root = cli.tools_mod.canonical("/tmp")
        reg = Reg([{"name": "reverse-claude", "kind": "reverse-agent",
                    "windows": [{"meta": {"provider": "claude",
                                          "client_root": root,
                                          "remote_host": "u@a"}}]}])
        self.assertEqual(cli.free_name(reg, "reverse-codex"), "reverse-codex")
        self.assertEqual(cli.free_name(reg, "reverse-claude"),
                         "reverse-claude-2")
        self.assertEqual(cli.find_reverse_session(
            reg, "claude", "/tmp", {"address": "u@a"}), "reverse-claude")
        self.assertIsNone(cli.find_reverse_session(  # other host
            reg, "claude", "/tmp", {"address": "u@b"}))
        self.assertIsNone(cli.find_reverse_session(  # other folder
            reg, "claude", "/usr", {"address": "u@a"}))

    def test_remote_exec_never_hands_ssh_the_terminal(self):
        from unittest import mock
        from crowcli import cli
        with mock.patch.object(cli.subprocess, "run") as run:
            cli.remote_exec({"address": "u@h"}, ["true"])
            self.assertIs(run.call_args.kwargs["stdin"],
                          cli.subprocess.DEVNULL)
            cli.remote_exec({"address": "u@h"}, ["cat"], stdin_data="x")
            self.assertEqual(run.call_args.kwargs["input"], "x")



class ProxyStartupTests(unittest.TestCase):
    def test_tools_register_before_the_client_is_reachable(self):
        # The agent starts on the server before the client's tunnel is
        # up; agy gives up on an MCP server that doesn't answer its
        # handshake in time and never shows crow_client.
        import socket as socket_mod
        probe = socket_mod.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()  # nothing listens here
        config = json.dumps({"host": "127.0.0.1", "port": port,
                             "token": "t", "root": "/client/work"})
        proc = subprocess.Popen(
            [sys.executable, str(REPO / "crow"), "agent-proxy", config],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(proc.kill)
        started = time.time()
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1,
                                     "method": "initialize",
                                     "params": {}}) + "\n")
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2,
                                     "method": "tools/list"}) + "\n")
        proc.stdin.flush()
        first = json.loads(proc.stdout.readline())
        second = json.loads(proc.stdout.readline())
        self.assertLess(time.time() - started, 3)
        self.assertEqual(first["result"]["serverInfo"]["name"],
                         "crow-client")
        names = [t["name"] for t in second["result"]["tools"]]
        self.assertIn("read_file", names)
        self.assertIn("/client/work", second["result"]["tools"][0]
                      ["description"])


class TunnelMasterTests(unittest.TestCase):
    """Every tunnel to a server rides one master ssh connection: servers
    that cap connections per address turned most per-pane tunnels away."""

    FAKE_SSH = """#!/bin/sh
echo "$*" >> "$CROW_FAKE_LOG"
case " $* " in
  *" -M "*)  # master: the control socket appears once logged in
    while [ "$1" != "-S" ]; do shift; done
    touch "$2"; exec sleep 30 ;;
  *" -O forward "*)
    case " $* " in *" -L "*)
      for a in "$@"; do case "$a" in *.sock:*) touch "${a%%:*}";; esac; done;;
    esac
    exit 0 ;;
  *" -O cancel "*) exit 0 ;;
esac
exit 1
"""

    def setUp(self):
        from crowcli import cli
        self.cli = cli
        self.dir = tempfile.mkdtemp(prefix="cfs-", dir="/tmp")
        fake = Path(self.dir, "ssh")
        fake.write_text(self.FAKE_SSH)
        fake.chmod(0o755)
        self.log = Path(self.dir, "log")
        self.saved = dict(os.environ)
        os.environ.update(PATH=self.dir + ":" + os.environ["PATH"],
                          CROW_FAKE_LOG=str(self.log),
                          CROWCLI_HOME=self.dir)
        self.addCleanup(self.restore)

    def restore(self):
        self.cli.stop_masters()
        os.environ.clear()
        os.environ.update(self.saved)

    def calls(self, word):
        return [l for l in self.log.read_text().splitlines() if word in l]

    def test_one_master_carries_every_tunnel(self):
        cli = self.cli
        record = {"address": "u@h", "port": 2222}
        sock = os.path.join(self.dir, "p1.sock")
        pane = cli.open_tunnel(cli.ssh_tunnel_args(
            record, ["-L", sock + ":/remote/p1.sock"]))
        bridge = cli.open_tunnel(cli.ssh_tunnel_args(
            record, ["-R", "127.0.0.1:50000:127.0.0.1:40000"]))
        self.assertIsNone(pane.poll())
        self.assertIsNone(bridge.poll())
        self.assertTrue(os.path.exists(sock))
        self.assertEqual(len(self.calls(" -M ")), 1)  # one connection
        self.assertEqual(len(self.calls("-O forward")), 2)
        self.assertIn("-p 2222", self.calls(" -M ")[0])
        self.assertNotIn("ExitOnForwardFailure", self.calls(" -M ")[0])
        # quick commands reuse it too
        self.assertIn("ControlMaster=no", " ".join(
            cli.master_options(record)))
        pane.terminate()
        self.assertEqual(len(self.calls("-O cancel")), 1)
        self.assertEqual(pane.poll(), 255)
        self.assertIsNone(bridge.poll())
        cli.stop_masters()  # crow exits: the connection goes
        time.sleep(0.2)
        self.assertIsNotNone(bridge.poll())
        self.assertEqual(cli.master_options(record), [])

    def test_a_later_crow_reuses_the_open_connection(self):
        # Re-attach = a new crow process: it adopts the master the last
        # one left, with no new login (a server may refuse new ones).
        cli = self.cli
        record = {"address": "u@h"}
        first = cli.open_tunnel(cli.ssh_tunnel_args(
            record, ["-R", "127.0.0.1:50000:127.0.0.1:40000"]))
        self.assertIsNone(first.poll())
        left = dict(cli.MASTERS)
        cli.MASTERS.clear()  # as seen from the next crow process
        self.addCleanup(lambda: [p.terminate() for p in left.values()])
        Path(self.dir, "ssh").write_text(self.FAKE_SSH.replace(
            '*" -O cancel "*) exit 0 ;;',
            '*" -O cancel "*) exit 0 ;;\n  *" -O check "*) exit 0 ;;'))
        again = cli.open_tunnel(cli.ssh_tunnel_args(
            record, ["-R", "127.0.0.1:50001:127.0.0.1:40000"]))
        self.assertIsNone(again.poll())
        self.assertEqual(len(self.calls(" -M ")), 1)  # still one login
        self.assertTrue(cli.master_options(record))

    def test_a_new_master_gets_its_own_socket(self):
        # The master it replaces removes its socket when it exits: if they
        # shared a path, that took the new master's socket with it.
        cli = self.cli
        record = {"address": "u@h"}
        first = cli.open_tunnel(cli.ssh_tunnel_args(
            record, ["-R", "127.0.0.1:50000:127.0.0.1:40000"]))
        old_path = first.path
        cli.MASTERS[old_path].kill()  # it drops
        cli.MASTERS[old_path].wait()
        second = cli.open_tunnel(cli.ssh_tunnel_args(
            record, ["-R", "127.0.0.1:50000:127.0.0.1:40000"]))
        self.assertIsNone(second.poll())
        self.assertNotEqual(second.path, old_path)
        os.unlink(old_path)  # the old one cleans up after itself...
        self.assertTrue(os.path.exists(second.path))  # ...not the new one
        self.assertEqual(cli.find_master("u@h", cli._tunnel_parts(
            cli.ssh_tunnel_args(record, []))[0]), second.path)

    def test_a_refused_login_says_why(self):
        cli = self.cli
        Path(self.dir, "ssh").write_text(
            "#!/bin/sh\necho 'Connection reset by 10.0.0.1 port 22' >&2\n"
            "exit 255\n")
        tunnel = cli.open_tunnel(cli.ssh_tunnel_args(
            {"address": "u@h"}, ["-R", "127.0.0.1:1:127.0.0.1:2"]))
        self.assertEqual(tunnel.poll(), 255)
        self.assertIn("Connection reset", cli.tunnel_error(tunnel))


    DEAD_SSH = """#!/bin/sh
echo "$*" >> "$CROW_FAKE_LOG"
case "$*" in *u@dead*) sleep 2; echo "Operation timed out" >&2; exit 255;; esac
"""

    def dead_server(self):
        """ssh to u@dead takes 2 s to fail; other servers work."""
        Path(self.dir, "ssh").write_text(
            self.DEAD_SSH + self.FAKE_SSH.split("\n", 2)[2])
        self.cli.SERVERS.clear()
        self.addCleanup(self.cli.SERVERS.clear)

    def test_a_dead_server_does_not_hold_up_other_sessions(self):
        from unittest import mock
        cli = self.cli
        self.dead_server()

        def session(name, host):
            meta = {"client_root": "/ws", "remote_host": host,
                    "bridge_remote_port": 50000,
                    "remote_socket": "/tmp/x/%s.sock" % name}
            return {"name": name, "kind": "reverse-agent", "windows": [
                {"id": "w" + name, "name": "w", "meta": dict(meta),
                 "panes": [{"id": name, "meta": dict(meta)}],
                 "layout": {"leaf": name}}]}
        local = {"name": "main", "kind": "local", "windows": [
            {"id": "wl", "name": "w", "meta": {},
             "panes": [{"id": "l", "meta": {}}], "layout": {"leaf": "l"}}]}
        alive = session("ok", "u@h")
        reg = mock.Mock()
        reg.data = {"sessions": [session("gone", "u@dead"), alive, local]}
        forwards = {}
        with mock.patch.object(cli.registry_mod, "load_registry",
                               return_value=reg), \
                mock.patch.object(cli, "ensure_bridge", return_value={
                    "port": 40000, "token": "t"}):
            watcher = threading.Thread(target=cli.keep_bridge_tunnels,
                                       args=(forwards,))
            watcher.start()
            deadline = time.time() + 5
            while time.time() < deadline and not (
                    self.log.exists() and self.calls("u@dead")):
                time.sleep(0.01)
            start = time.time()
            cli.ensure_reverse_forwards(reg, local, forwards)
            self.assertLess(time.time() - start, 0.5)
            cli.ensure_reverse_forwards(reg, alive, forwards)
            self.assertTrue(watcher.is_alive())  # still trying u@dead
            self.assertEqual(cli.reverse_tunnel_state(alive, forwards), "up")
            watcher.join()
            # It rests now: the next round doesn't try it again...
            tried = len(self.calls("u@dead"))
            cli.keep_bridge_tunnels(forwards)
            self.assertEqual(len(self.calls("u@dead")), tried)
            # ...unless the network changed.
            with mock.patch.object(cli, "route_to", return_value="10.9.9.9"):
                cli.keep_bridge_tunnels(forwards)
            self.assertEqual(len(self.calls("u@dead")), tried + 1)

    def test_waiting_for_a_failed_login_does_not_repeat_it(self):
        cli = self.cli
        self.dead_server()
        args = cli.ssh_tunnel_args({"address": "u@dead"},
                                   ["-R", "127.0.0.1:1:127.0.0.1:2"])
        tunnels = []
        threads = [threading.Thread(
            target=lambda: tunnels.append(cli.open_tunnel(args)))
            for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual([t.poll() for t in tunnels], [255, 255])
        self.assertEqual(len(self.calls(" -M ")), 1)
        # Asked for again later (a click on the session): tried at once.
        cli.open_tunnel(args)
        self.assertEqual(len(self.calls(" -M ")), 2)

    def test_retries_slow_down_and_start_over_after_a_login(self):
        from unittest import mock
        cli = self.cli
        server = cli.Server("u@h")
        with mock.patch.object(cli, "route_to", return_value="10.0.0.2"):
            for rest in (10, 30, 60, 300, 300):
                server.failed("x")
                server.failed_at = time.time() - rest + 2
                self.assertTrue(server.resting())
                server.failed_at = time.time() - rest - 1
                self.assertFalse(server.resting())
        cli.SERVERS.clear()
        self.addCleanup(cli.SERVERS.clear)
        args = cli.ssh_tunnel_args({"address": "u@h"},
                                   ["-R", "127.0.0.1:1:127.0.0.1:2"])
        options, _forward, address = cli._tunnel_parts(args)
        cli.server_for(address, options).fails = 3
        self.assertIsNone(cli.open_tunnel(args).poll())
        self.assertFalse(cli.server_for(address, options).resting())


class RemoteForwardTests(unittest.TestCase):
    """Remote reverse panes: one -R per bridge port, one -L per pane,
    kept across re-attaches and closed when their pane is gone."""

    def test_forwards_cover_every_pane_and_persist(self):
        from unittest import mock
        from crowcli import cli
        home = tempfile.mkdtemp(prefix="cch-", dir="/tmp")
        meta = {"client_root": "/ws", "provider": "claude",
                "remote_host": "u@h", "bridge_remote_port": 50000,
                "remote_socket": "/tmp/crow-cli-sessions-501/p1.sock"}

        def pane(pid):
            return {"id": pid, "name": pid, "cwd": "/", "command": None,
                    "meta": dict(meta)}
        win1 = {"id": "w1", "name": "claude", "meta": dict(meta),
                "panes": [pane("p1"), pane("p2")], "active_pane": 0,
                "layout": {"split": "v", "ratio": 0.5, "a": {"leaf": "p1"},
                           "b": {"leaf": "p2"}}}
        win2 = {"id": "w2", "name": "claude-2", "meta": dict(meta),
                "panes": [pane("p3")], "active_pane": 0,
                "layout": {"leaf": "p3"}}
        session = {"name": "r", "kind": "reverse-agent",
                   "windows": [win1, win2]}

        class Reg(object):
            data = {"sessions": [session]}
        procs = []

        def popen(args, **_kwargs):
            proc = mock.Mock()
            proc.poll.return_value = None
            proc.crow_started = time.time()
            proc.args = args
            if "-L" in args:
                Path(args[args.index("-L") + 1].split(":")[0]).touch()
            procs.append(proc)
            return proc
        forwards = {}
        with mock.patch.dict(os.environ, {"CROWCLI_HOME": home}), \
                mock.patch.object(cli, "ensure_bridge",
                                  return_value={"port": 40000,
                                                "token": "t"}), \
                mock.patch.object(cli, "open_tunnel", popen):
            cli.ensure_reverse_forwards(Reg(), session, forwards)
            self.assertEqual(sorted(k[0] for k in forwards),
                             ["bridge", "pane", "pane", "pane"])
            remote = [p.args[p.args.index("-L") + 1].split(":")[1]
                      for p in procs if "-L" in p.args]
            self.assertEqual(sorted(remote), [
                "/tmp/crow-cli-sessions-501/%s.sock" % i
                for i in ("p1", "p2", "p3")])
            self.assertEqual(win2["meta"]["session_root"],
                             os.path.join(home, "forwards"))
            # Re-attach: nothing restarted.
            cli.ensure_reverse_forwards(Reg(), session, forwards)
            self.assertEqual(len(procs), 4)
            # p2 killed: its tunnel closes, the others stay.
            win1["panes"] = win1["panes"][:1]
            win1["layout"] = {"leaf": "p1"}
            gone = forwards[("pane", "p2")]
            cli.ensure_reverse_forwards(Reg(), session, forwards)
            gone.terminate.assert_called_once()
            self.assertNotIn(("pane", "p2"), forwards)
            self.assertEqual(len(procs), 4)
            self.assertEqual(cli.reverse_tunnel_state(session, forwards),
                             "up")

    def test_other_reverse_sessions_keep_their_tool_tunnel(self):
        # Viewing a local session (or another one) must not leave a
        # reverse agent without its crow_client tools.
        from unittest import mock
        from crowcli import cli
        home = tempfile.mkdtemp(prefix="cch-", dir="/tmp")
        meta = {"client_root": "/ws", "provider": "agy",
                "remote_host": "u@h", "bridge_remote_port": 50001,
                "remote_socket": "/tmp/crow-cli-sessions-501/q1.sock"}
        reverse = {"name": "rev", "kind": "reverse-agent", "windows": [
            {"id": "w1", "name": "agy", "meta": dict(meta),
             "panes": [{"id": "q1", "name": "q1", "cwd": "/",
                        "command": None, "meta": dict(meta)}],
             "active_pane": 0, "layout": {"leaf": "q1"}}]}
        local = {"name": "main", "kind": "local", "windows": [
            {"id": "w2", "name": "w", "meta": {},
             "panes": [{"id": "l1", "name": "l1", "cwd": "/",
                        "command": None, "meta": {}}],
             "active_pane": 0, "layout": {"leaf": "l1"}}]}

        class Reg(object):
            data = {"sessions": [reverse, local]}
        procs = []

        def popen(args, **_kwargs):
            proc = mock.Mock()
            proc.poll.return_value = None
            proc.crow_started = time.time()
            proc.args = args
            procs.append(proc)
            return proc
        forwards = {}
        with mock.patch.dict(os.environ, {"CROWCLI_HOME": home}), \
                mock.patch.object(cli, "ensure_bridge",
                                  return_value={"port": 40001,
                                                "token": "t"}), \
                mock.patch.object(cli.registry_mod, "load_registry",
                                  return_value=Reg()), \
                mock.patch.object(cli, "open_tunnel", popen):
            self.assertIsNone(cli.reverse_tunnel_state(reverse, forwards))
            # Switching to the local session doesn't open it (that could
            # mean waiting for a dead server): the watcher does.
            cli.ensure_reverse_forwards(Reg(), local, forwards)
            self.assertEqual(forwards, {})
            cli.keep_bridge_tunnels(forwards)
            self.assertEqual([k[0] for k in forwards], ["bridge"])
            self.assertIn("127.0.0.1:50001:127.0.0.1:40001", procs[0].args)
            self.assertEqual(cli.reverse_tunnel_state(reverse, forwards),
                             "up")
            # it drops while out of view: shown, then reopened
            procs[0].poll.return_value = 1
            self.assertEqual(cli.reverse_tunnel_state(reverse, forwards),
                             "down")
            cli.ensure_reverse_forwards(Reg(), local, forwards)
            self.assertEqual(len(procs), 1)
            procs[0].crow_started = 0
            cli.keep_bridge_tunnels(forwards)
            self.assertEqual(len(procs), 2)
            self.assertEqual(cli.reverse_tunnel_state(reverse, forwards),
                             "up")


class RuntimeStampTests(unittest.TestCase):
    """The server copy of crow is refreshed whenever it differs, on every
    agent start, not only when a session is first created."""

    def setUp(self):
        from crowcli import cli
        self.cli = cli
        self.saved = (cli.remote_exec, cli.remote_install)
        self.remote = {"stamp": ""}
        self.installs = []

        class Done(object):
            def __init__(self, out=""):
                self.stdout = out

        def remote_exec(host, argv, check=True, timeout=30, stdin_data=None):
            if argv[:1] == ["cat"]:
                return Done(self.remote["stamp"] + "\n")
            if stdin_data is not None:
                self.remote["stamp"] = stdin_data.strip()
            return Done()
        cli.remote_exec = remote_exec
        cli.remote_install = lambda host: self.installs.append(host)

    def tearDown(self):
        self.cli.remote_exec, self.cli.remote_install = self.saved

    def test_installs_once_per_version(self):
        host = {"address": "u@h"}
        self.assertTrue(self.cli.ensure_runtime(host))  # stale/missing
        self.assertEqual(self.remote["stamp"], self.cli.runtime_stamp())
        self.assertFalse(self.cli.ensure_runtime(host))  # up to date
        self.assertEqual(len(self.installs), 1)
        self.remote["stamp"] = "0123456789abcdef"  # an older crow
        self.assertTrue(self.cli.ensure_runtime(host))
        self.assertEqual(len(self.installs), 2)

    def test_restarting_a_pane_checks_the_runtime(self):
        import inspect
        source = inspect.getsource(self.cli.start_reverse_pane)
        self.assertIn("ensure_runtime(record)", source)


class SocketForwardRetryTests(unittest.TestCase):
    """A pane's -L forward that dies at once (the server turning away one
    of many ssh connections opened together) is tried again before the
    session is called broken."""

    def test_a_forward_that_dies_once_is_reopened(self):
        from crowcli import cli
        home = tempfile.mkdtemp(prefix="cfh-", dir="/tmp")
        saved = (cli.open_tunnel, cli.ensure_bridge,
                 os.environ.get("CROWCLI_HOME"))
        os.environ["CROWCLI_HOME"] = home
        opened = []

        class Proc(object):
            def __init__(self, code):
                self.code = code

            def poll(self):
                return self.code

            def terminate(self):
                pass

        def open_tunnel(args):
            forward = [a for a in args if a.endswith(".sock")
                       or ".sock:" in a]
            opened.append(args)
            if forward and sum(1 for a in opened if a == args) == 1:
                return Proc(255)  # turned away the first time
            if forward:
                Path(forward[0].split(":")[0]).touch()
            return Proc(None)
        cli.open_tunnel = open_tunnel
        cli.ensure_bridge = lambda root: {"port": 4000, "token": "t"}
        try:
            meta = {"client_root": "/tmp", "remote_host": "u@h",
                    "bridge_remote_port": 50000,
                    "remote_socket": "/tmp/x/p1.sock"}
            session = {"name": "rev", "kind": "reverse-agent", "windows": [
                {"id": "w", "name": "w", "meta": dict(meta),
                 "panes": [{"id": "p1", "meta": dict(meta)}],
                 "layout": {"leaf": "p1"}}]}

            class Reg(object):
                data = {"sessions": [session]}
            forwards = {}
            cli.ensure_reverse_forwards(Reg(), session, forwards)
            self.assertIsNone(forwards[("pane", "p1")].poll())
            self.assertEqual(sum(1 for a in opened if "-L" in a), 2)
        finally:
            cli.open_tunnel, cli.ensure_bridge = saved[:2]
            if saved[2] is None:
                os.environ.pop("CROWCLI_HOME", None)
            else:
                os.environ["CROWCLI_HOME"] = saved[2]


class BridgeWatchTests(unittest.TestCase):
    def test_dead_tool_tunnels_reopen_and_stale_ports_are_cleared(self):
        from unittest import mock
        from crowcli import cli
        meta = {"client_root": "/ws", "provider": "agy",
                "remote_host": "u@h", "bridge_remote_port": 50002}
        session = {"name": "rev", "kind": "reverse-agent", "windows": [
            {"id": "w1", "name": "agy", "meta": dict(meta),
             "panes": [{"id": "q1", "name": "q1", "cwd": "/",
                        "command": None, "meta": dict(meta)}],
             "active_pane": 0, "layout": {"leaf": "q1"}}]}
        reg = mock.Mock()
        reg.data = {"sessions": [session]}
        procs = []

        def popen(args, **_kwargs):
            proc = mock.Mock()
            proc.poll.return_value = None
            proc.crow_started = time.time()
            procs.append(proc)
            return proc
        forwards = {}
        with mock.patch.object(cli.registry_mod, "load_registry",
                               return_value=reg), \
                mock.patch.object(cli, "ensure_bridge",
                                  return_value={"port": 40002,
                                                "token": "tok"}), \
                mock.patch.object(cli, "clear_stale_remote_port") as clear, \
                mock.patch.object(cli, "open_tunnel", popen):
            cli.keep_bridge_tunnels(forwards)
            self.assertEqual(len(procs), 1)
            cli.keep_bridge_tunnels(forwards)  # alive: left alone
            self.assertEqual(len(procs), 1)
            # died at once (port still held after a sleep): clear, retry
            procs[0].poll.return_value = 255
            cli.keep_bridge_tunnels(forwards)
            self.assertEqual(clear.call_args[0][1:], (50002, "tok"))
            self.assertEqual(len(procs), 2)
            # died after running a while (network drop): just reopen
            procs[1].poll.return_value = 255
            procs[1].crow_started = 0
            clear.reset_mock()
            cli.keep_bridge_tunnels(forwards)
            clear.assert_not_called()
            self.assertEqual(len(procs), 3)


class McpEndToEndTests(unittest.TestCase):
    """The agent's view: JSON-RPC over the real proxy → bridge → tools,
    every crow_client tool on its happy path and at its edges."""

    def setUp(self):
        self.ws = tempfile.TemporaryDirectory(prefix="ccw-", dir="/tmp")
        self.outside = tempfile.TemporaryDirectory(prefix="cco-", dir="/tmp")
        self.root = os.path.realpath(self.ws.name)
        Path(self.outside.name, "secret.txt").write_text("SECRET")
        os.symlink(self.outside.name, os.path.join(self.root, "link"))
        self.token = "t" * 32
        self.bridge = subprocess.Popen(
            [sys.executable, CROW, "agent-bridge", "--root", self.root,
             "--token", self.token], stdout=subprocess.PIPE, text=True)
        self.port = json.loads(self.bridge.stdout.readline())["port"]
        self.proxy = self.start_proxy(self.port, self.token)
        self.next_id = 0

    def tearDown(self):
        for proc in (self.proxy, self.bridge):
            proc.kill()
            proc.wait()
            for stream in (proc.stdin, proc.stdout):
                if stream:
                    stream.close()
        self.ws.cleanup()
        self.outside.cleanup()

    def start_proxy(self, port, token):
        return subprocess.Popen(
            [sys.executable, CROW, "agent-proxy", json.dumps(
                {"host": "127.0.0.1", "port": port, "token": token})],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def rpc(self, method, params=None, proxy=None):
        proxy = proxy or self.proxy
        self.next_id += 1
        proxy.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.next_id,
                                      "method": method,
                                      "params": params or {}}) + "\n")
        proxy.stdin.flush()
        return json.loads(proxy.stdout.readline())

    def call(self, name, **arguments):
        response = self.rpc("tools/call", {"name": name,
                                           "arguments": arguments})
        result = response["result"]
        text = result["content"][0]["text"]
        if result.get("isError"):
            return None, text
        return json.loads(text), None

    def test_handshake_lists_the_tools(self):
        init = self.rpc("initialize", {"protocolVersion": "2024-11-05"})
        self.assertEqual(init["result"]["serverInfo"]["name"], "crow-client")
        names = [t["name"] for t in self.rpc("tools/list")["result"]["tools"]]
        self.assertEqual(names, ["workspace_info", "list_directory",
                                 "read_file", "write_file", "edit_file",
                                 "shell", "list_agents",
                                 "send_agent_message",
                                 "read_agent_messages"])
        self.assertIn("error", self.rpc("no/such/method"))
        _value, error = self.call("rm_rf")
        self.assertIn("Unknown", error)

    def test_files_stay_inside_the_workspace(self):
        info, _ = self.call("workspace_info")
        self.assertEqual(info["root"], self.root)
        written, _ = self.call("write_file", path="d/e/새 파일.txt",
                               text="한글\n")
        self.assertTrue(written["written"])
        read, _ = self.call("read_file", path="d/e/새 파일.txt")
        self.assertEqual(read["text"], "한글\n")
        listing, _ = self.call("list_directory", path="d")
        self.assertEqual(listing, [{"name": "e", "directory": True}])
        for path in ("../x", "/etc/hosts", "link/secret.txt",
                     self.outside.name + "/secret.txt"):
            value, error = self.call("read_file", path=path)
            self.assertIsNone(value, path)
            self.assertIn("outside", error, path)
        _value, error = self.call("write_file", path="link/new.txt",
                                  text="x")
        self.assertIn("outside", error)
        self.assertFalse(os.path.exists(
            os.path.join(self.outside.name, "new.txt")))

    def test_write_and_edit_refuse_ambiguity(self):
        self.call("write_file", path="a.txt", text="one one")
        _value, error = self.call("write_file", path="a.txt", text="x")
        self.assertIn("exists", error)
        _value, error = self.call("edit_file", path="a.txt",
                                  old_text="one", new_text="two")
        self.assertIn("exactly once", error)
        self.call("edit_file", path="a.txt", old_text="one one",
                  new_text="two")
        self.assertEqual(Path(self.root, "a.txt").read_text(), "two")

    def test_big_and_binary_files(self):
        Path(self.root, "big.txt").write_text("x" * 250000)
        read, _ = self.call("read_file", path="big.txt")
        self.assertEqual((len(read["text"]), read["truncated"]),
                         (200000, True))
        Path(self.root, "bin").write_bytes(b"\xff\xfe\x00")
        value, error = self.call("read_file", path="bin")
        self.assertIsNone(value)
        self.assertTrue(error)

    def test_shell_runs_on_the_client_in_the_workspace(self):
        done, _ = self.call("shell", command="pwd; echo 한글; exit 3")
        self.assertEqual(done["exit_code"], 3)
        self.assertEqual(done["output"].splitlines(), [self.root, "한글"])
        _value, error = self.call("shell", command="pwd",
                                  cwd=self.outside.name)
        self.assertIn("outside", error)
        _value, error = self.call("shell", command="sleep 5", timeout=1)
        self.assertIn("time", error)

    def test_long_calls_and_quiet_spells_keep_the_connection(self):
        # The proxy connects with a 5 s timeout; it must not stay on the
        # socket, or a slow command reads as a dropped client.
        done, error = self.call("shell", command="sleep 7; echo slow")
        self.assertIsNone(error)
        self.assertEqual(done["output"].strip(), "slow")
        time.sleep(6)
        info, error = self.call("workspace_info")
        self.assertIsNone(error)
        self.assertEqual(info["root"], self.root)

    def test_bridge_refuses_a_wrong_token(self):
        import socket
        sock = socket.create_connection(("127.0.0.1", self.port))
        sock.sendall(b'{"crow_bridge_token": "wrong"}\n')
        sock.settimeout(3)
        self.assertEqual(sock.recv(100), b"")  # closed without a reply
        sock.close()
        info, _ = self.call("workspace_info")  # the real proxy still works
        self.assertEqual(info["root"], self.root)


class ReverseCapabilityTests(unittest.TestCase):
    """What a reverse agent may use beyond crow_client (web, subagents),
    the client's project instructions, and resumable history."""

    def setUp(self):
        from unittest import mock
        self.home = tempfile.mkdtemp(prefix="cch-", dir="/tmp")
        self.bin = tempfile.mkdtemp(prefix="ccb-", dir="/tmp")
        self.ws = tempfile.mkdtemp(prefix="ccw-", dir="/tmp")
        helps = {
            "claude": "--tools --mcp-config --strict-mcp-config --settings",
            "codex": "--dangerously-bypass-hook-trust --search",
            "grok": "--rules --always-approve"}
        for name, text in helps.items():
            path = Path(self.bin, name)
            path.write_text("#!/bin/sh\necho '%s'\n" % text)
            path.chmod(0o755)
        agy = Path(self.bin, "agy")  # its --help goes to stderr
        agy.write_text("#!/bin/sh\necho '  --settings  JSON' >&2\n")
        agy.chmod(0o755)
        patcher = mock.patch.dict(os.environ, HOME=self.home,
                                  PATH=self.bin + ":/usr/bin:/bin")
        patcher.start()
        self.addCleanup(patcher.stop)
        for var in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):
            patcher = mock.patch.dict(os.environ)
            patcher.start()
            os.environ.pop(var, None)
            self.addCleanup(patcher.stop)
        import shutil
        for folder in (self.home, self.bin, self.ws):
            self.addCleanup(shutil.rmtree, folder, True)

    def launch_argv(self, provider, **extra):
        request = dict({"provider": provider, "client_id": "cid",
                        "client_root": self.ws, "bridge_port": 1,
                        "token": "t", "python": sys.executable}, **extra)
        prepared = reverse.prepare(request)
        launch = json.loads(Path(prepared["launch"], "launch.json")
                            .read_text())
        return launch["argv"]

    def test_web_and_subagents_are_open_server_tools_stay_shut(self):
        argv = self.launch_argv("claude")
        tools_list = argv[argv.index("--tools") + 1].split(",")
        for name in ("WebSearch", "WebFetch", "Task"):
            self.assertIn(name, tools_list)
        for name in ("Bash", "Read", "Edit"):
            self.assertNotIn(name, tools_list)
        self.assertIn("--strict-mcp-config", argv)
        codex = self.launch_argv("codex")
        self.assertIn("--search", codex)
        self.assertNotIn("multi_agent", codex)
        grok = self.launch_argv("grok")
        self.assertNotIn("--no-subagents", grok)
        denied = [grok[i + 1] for i, a in enumerate(grok) if a == "--deny"]
        self.assertIn("Bash", denied)
        self.assertNotIn("WebSearch", denied)
        import io
        for name, allowed in [("WebSearch", True), ("WebFetch", True),
                              ("Task", True), ("Bash", False),
                              ("Read", False), ("Write", False),
                              ("mcp__notion__search", False)]:
            old = sys.stdin
            sys.stdin = io.StringIO(json.dumps({"tool_name": name}))
            try:
                decision = reverse.guard()["hookSpecificOutput"][
                    "permissionDecision"]
            finally:
                sys.stdin = old
            self.assertEqual(decision, "allow" if allowed else "deny", name)

    def test_agy_gets_crow_client_guard_and_rules_in_its_own_folder(self):
        notes = "--- AGENTS.md ---\n" + "한글 규칙\n" * 5000
        request = {"provider": "agy", "client_id": "cid",
                   "client_root": self.ws, "bridge_port": 1, "token": "t",
                   "python": sys.executable, "project_notes": notes}
        prepared = reverse.prepare(request)
        launch = prepared["launch"]
        # per launch, so two panes on one folder never share a token
        self.assertEqual(prepared["directory"], launch)
        self.assertNotEqual(reverse.prepare(request)["launch"], launch)
        plugin = Path(launch, ".agents", "plugins", "crow-client")
        servers = json.loads((plugin / "mcp_config.json").read_text())
        self.assertIn("agent-proxy",
                      servers["mcpServers"]["crow_client"]["args"])
        hooks = json.loads((plugin / "hooks.json").read_text())
        command = hooks["crow-guard"]["PreToolUse"][0]["hooks"][0]["command"]
        self.assertIn("agent-guard", command)
        self.assertIn(self.ws, (plugin / "rules" / "AGENTS.md").read_text())
        rules = (plugin / "rules" / "GEMINI.md").read_text()
        self.assertIn("한글 규칙", rules)
        self.assertLessEqual(len(rules.encode()), reverse.AGY_RULE_MAX + 50)
        argv = json.loads(Path(launch, "launch.json").read_text())["argv"]
        settings = json.loads(Path(argv[argv.index("--settings") + 1])
                              .read_text())
        self.assertEqual(settings["trustedWorkspaces"], [launch])
        self.assertIn("mcp(crow-client_crow_client/shell)",
                      settings["permissions"]["allow"])
        self.assertNotIn("--dangerously-skip-permissions", argv)
        resumed = reverse.prepare(dict(request, session_id="abc-1"))
        argv = json.loads(Path(resumed["launch"], "launch.json")
                          .read_text())["argv"]
        self.assertEqual(argv[-2:], ["--conversation", "abc-1"])
        # one sign-in lasts: a token file, not the Keychain ssh can't open
        self.assertIn("AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 exec ",
                      prepared["command"])
        claude = reverse.prepare(dict(request, provider="claude"))
        self.assertNotIn("AGY_CLI_FORCE_FILE_TOKEN_STORAGE",
                         claude["command"])

    def test_agy_guard(self):
        import io
        artifacts = os.path.join(self.home, "brain", "c1")
        schemas = os.path.join(self.home, ".gemini", "antigravity-cli",
                               "mcp", "crow-client_crow_client")

        def decide(name, args):
            old = sys.stdin
            sys.stdin = io.StringIO(json.dumps({
                "toolCall": {"name": name, "args": args},
                "artifactDirectoryPath": artifacts}))
            try:
                return reverse.guard()["decision"]
            finally:
                sys.stdin = old
        cases = [
            ("call_mcp_tool", {"ServerName": "crow-client_crow_client",
                               "ToolName": "shell"}, "allow"),
            ("call_mcp_tool", {"ServerName": "notion", "ToolName": "x"},
             "deny"),
            ("call_mcp_tool", {"ServerName": "evil_crow_client_x"}, "deny"),
            ("search_web", {"query": "x"}, "allow"),
            ("invoke_subagent", {}, "allow"),
            ("run_command", {"CommandLine": "pwd"}, "deny"),
            ("read_file", {"Path": "/etc/hosts"}, "deny"),
            ("read_file", {"Path": schemas + "/shell.json"}, "allow"),
            ("read_file", {"Path": schemas + "/../../../settings.json"},
             "deny"),
            ("write_file", {"TargetFile": schemas + "/x.json"}, "deny"),
            ("write_file", {"TargetFile": artifacts + "/plan.md"}, "allow"),
            ("edit_file", {"TargetFile": artifacts + "/plan.md",
                           "Other": "/etc/passwd"}, "allow"),
            ("write_file", {}, "deny"),
            ("swarm", {}, "deny"),
        ]
        for name, args, expected in cases:
            self.assertEqual(decide(name, args), expected, (name, args))

    def test_project_notes_reach_the_instructions(self):
        Path(self.ws, "CLAUDE.md").write_text("Use tabs. 한글 OK\n")
        Path(self.ws, ".claude").mkdir()
        Path(self.ws, ".claude", "CLAUDE.md").write_text("Nested rule\n")
        Path(self.ws, "AGENTS.md").write_text("x" * 40000)
        notes = reverse.project_notes(self.ws)
        self.assertLess(notes.index("--- CLAUDE.md ---"),
                        notes.index("--- .claude/CLAUDE.md ---"))
        self.assertIn("Use tabs. 한글 OK", notes)
        self.assertIn("[… truncated]", notes)
        self.assertLess(len(notes), reverse.NOTES_MAX + 500)
        self.assertEqual(reverse.project_notes(self.bin), "")
        argv = self.launch_argv("claude", project_notes=notes)
        prompt = argv[argv.index("--append-system-prompt") + 1]
        self.assertIn("Project instructions from the client", prompt)
        self.assertIn("Nested rule", prompt)

    def write_lines(self, path, entries):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(e) + "\n" for e in entries))

    def test_history_lists_this_folders_conversations_newest_first(self):
        import re as re_mod
        workspace = reverse.server_workspace("cid", self.ws)
        claude = Path(self.home, ".claude", "projects",
                      re_mod.sub(r"[^A-Za-z0-9]", "-", workspace))
        self.write_lines(claude / "old.jsonl", [
            {"type": "user", "isMeta": True, "message": {"content": "meta"}},
            {"type": "user", "message": {"content": "<command-name>x"}},
            {"type": "user", "message": {"content": [
                {"type": "text", "text": "로그인 버그   고쳐줘"}]}}])
        self.write_lines(claude / "new.jsonl", [
            {"type": "summary", "summary": "README 정리"},
            {"type": "user", "message": {"content": "readme"}}])
        self.write_lines(claude / "empty.jsonl", [{"type": "system"}])
        os.utime(claude / "old.jsonl", (1000, 1000))
        listed = reverse.history({"provider": "claude", "client_id": "cid",
                                  "client_root": self.ws})
        self.assertEqual([(i["id"], i["title"]) for i in listed],
                         [("new", "README 정리"), ("old", "로그인 버그 고쳐줘")])
        sessions = Path(self.home, ".codex", "sessions", "2026", "11")
        self.write_lines(sessions / "rollout-a.jsonl", [
            {"type": "session_meta", "payload": {"id": "A",
                                                 "cwd": workspace}},
            {"type": "event_msg", "payload": {"type": "user_message",
                                              "message": "codex 질문"}}])
        self.write_lines(sessions / "rollout-b.jsonl", [
            {"type": "session_meta", "payload": {"id": "B",
                                                 "cwd": "/elsewhere"}},
            {"type": "event_msg", "payload": {"type": "user_message",
                                              "message": "other"}}])
        listed = reverse.history({"provider": "codex", "client_id": "cid",
                                  "client_root": self.ws})
        self.assertEqual([(i["id"], i["title"]) for i in listed],
                         [("A", "codex 질문")])
        self.assertEqual(reverse.history({"provider": "grok",
                                          "client_id": "cid",
                                          "client_root": self.ws}), [])
        # the server command the client calls over ssh
        result = subprocess.run(
            [sys.executable, CROW, "agent-history"], input=json.dumps(
                {"provider": "claude", "client_id": "cid",
                 "client_root": self.ws}), capture_output=True, text=True)
        self.assertEqual([i["id"] for i in json.loads(result.stdout)],
                         ["new", "old"])

    def test_resume_passes_the_conversation_to_the_agent(self):
        argv = self.launch_argv("claude", session_id="abc-123")
        self.assertEqual(argv[-2:], ["--resume", "abc-123"])
        argv = self.launch_argv("codex", session_id="abc-123")
        self.assertEqual(argv[-2:], ["resume", "abc-123"])
