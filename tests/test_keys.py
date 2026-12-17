"""SSH keys / host check / ssh connect (Crow's SSH Keys + SSH command)."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
CROW = str(REPO / "crow")


class KeyTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory(prefix="cch-", dir="/tmp")
        self.user_home = tempfile.TemporaryDirectory(prefix="ccu-",
                                                     dir="/tmp")
        self.root = tempfile.TemporaryDirectory(prefix="ccr-", dir="/tmp")
        self.env = dict(os.environ, CROWCLI_HOME=self.home.name,
                        CROWCLI_SESSION_ROOT=self.root.name,
                        HOME=self.user_home.name,
                        SHELL="/bin/sh", TERM="xterm-256color")

    def tearDown(self):
        subprocess.run([CROW, "kill-session", "-t", "ssh-bad"],
                       env=self.env, capture_output=True, timeout=30)
        self.home.cleanup()
        self.user_home.cleanup()
        self.root.cleanup()

    def cli(self, *args, **kwargs):
        check = kwargs.pop("check", True)
        result = subprocess.run([CROW] + list(args), env=self.env,
                                capture_output=True, text=True, timeout=30)
        if check and result.returncode != 0:
            raise AssertionError("%s failed: %s%s" % (
                args, result.stdout, result.stderr))
        return result

    def test_host_alias_save_rename_and_clash(self):
        from unittest import mock
        from crowcli import cli, registry
        with mock.patch.dict(os.environ, CROWCLI_HOME=self.home.name):
            cli.host_form_save("root@10.0.0.5", "", None, name="회사서버")
            cli.host_form_save("me@10.0.0.6", "22", None)
            hosts = registry.load_registry().data["hosts"]
            self.assertEqual([h["name"] for h in hosts],
                             ["회사서버", "10.0.0.6"])
            with self.assertRaisesRegex(ValueError, "이미 있는 별칭"):
                cli.host_form_save("x@y", "", None, name="10.0.0.6")
            with self.assertRaisesRegex(ValueError, "이미 있는 별칭"):
                cli.host_form_save("root@10.0.0.5", "", None,
                                   original="회사서버", name="10.0.0.6")
            with self.assertRaisesRegex(ValueError, "별칭은"):
                cli.host_form_save("x@y", "", None, name="a/b")
            cli.host_form_save("root@10.0.0.7", "", None,
                               original="회사서버", name="집")
            hosts = registry.load_registry().data["hosts"]
            self.assertEqual([(h["name"], h["address"]) for h in hosts],
                             [("집", "root@10.0.0.7"),
                              ("10.0.0.6", "me@10.0.0.6")])
            # Re-adding the same address under its derived name updates it.
            cli.host_form_save("me@10.0.0.6", "2222", None)
            self.assertEqual(len(registry.load_registry().data["hosts"]), 2)
        self.assertEqual(cli.derive_host_name("집"), "집")
        self.addCleanup(subprocess.run, [CROW, "kill-session", "-t", "ssh-집"],
                        env=self.env, capture_output=True, timeout=30)
        self.assertIn("ssh-집", self.cli("ssh", "집", "-d").stdout +
                      self.cli("ls").stdout)

    def test_key_lifecycle_and_host_binding(self):
        self.cli("key", "add", "work", "--passphrase", "")
        listing = self.cli("keys").stdout
        self.assertIn("work", listing)
        self.assertIn("SHA256:", listing)
        self.assertIn("ED25519", listing)
        shown = self.cli("key", "show", "work").stdout
        self.assertIn("ssh-ed25519", shown)
        # Bind the key to a host by name, then deletion must be refused.
        self.cli("host", "add", "bad", "--address", "root@127.0.0.1", "--key", "work")
        self.assertIn("crow_work", self.cli("hosts").stdout)
        refused = self.cli("key", "rm", "work", "--force", check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("사용 중인 키", refused.stdout + refused.stderr)
        self.cli("host", "rm", "bad")
        self.cli("key", "rm", "work", "--force")
        self.assertNotIn("crow_work", self.cli("keys").stdout)
        self.assertFalse(Path(self.user_home.name, ".ssh",
                              "crow_work").exists())

    def test_existing_keys_made_outside_crow_are_listed(self):
        home = Path(self.user_home.name)
        (home / ".ssh" / "keys").mkdir(parents=True)
        (home / "other").mkdir()

        def keygen(path, *extra):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "",
                            "-f", str(path), "-C", "t"] + list(extra),
                           check=True, stdin=subprocess.DEVNULL)
        keygen(home / ".ssh" / "keys" / "deploy")
        keygen(home / "other" / "work")
        # an old passphrase PEM key without .pub: no fingerprint readable
        subprocess.run(["ssh-keygen", "-q", "-t", "rsa", "-b", "2048",
                        "-m", "PEM", "-N", "secret1", "-f",
                        str(home / ".ssh" / "legacy")],
                       check=True, stdin=subprocess.DEVNULL)
        (home / ".ssh" / "legacy.pub").unlink()
        (home / ".ssh" / "config").write_text(
            "Host w\n  IdentityFile ~/other/work\n")
        listing = self.cli("keys").stdout
        for name in ("keys/deploy", "~/other/work", "legacy"):
            self.assertIn(name, listing)

    def test_key_import(self):
        self.cli("key", "add", "orig", "--passphrase", "")
        src = Path(self.user_home.name, ".ssh", "crow_orig")
        self.cli("key", "add", "copy", "--file", str(src))
        self.assertIn("copy", self.cli("keys").stdout)
        self.cli("key", "rm", "copy", "--force")
        self.assertTrue(src.exists())  # import unregisters only

    def test_key_rename_and_host_usage(self):
        self.cli("key", "add", "work", "--passphrase", "")
        self.cli("key", "rename", "work", "home")
        self.cli("host", "add", "box", "--address", "root@127.0.0.1",
                 "--key", "home")
        listing = self.cli("keys").stdout
        self.assertIn("home:", listing)
        self.assertIn("호스트: box", listing)
        clash = self.cli("key", "rename", "nope", "x", check=False)
        self.assertNotEqual(clash.returncode, 0)

    def test_host_check_reports_refused(self):
        self.cli("host", "add", "bad", "--address", "root@127.0.0.1", "--port", "1")
        result = self.cli("host", "check", "bad", check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("연결 실패", result.stdout)
        self.assertIn("연결 거부", result.stdout)

    def test_ssh_creates_ssh_session(self):
        self.cli("host", "add", "bad", "--address", "root@127.0.0.1", "--port", "1")
        self.cli("ssh", "bad", "-d")
        listing = self.cli("ls").stdout
        self.assertIn("ssh-bad", listing)
        self.assertIn("[ssh]", listing)

    def test_split_and_new_window_in_ssh_reconnect_to_the_host(self):
        import json
        import time
        self.cli("host", "add", "bad", "--address", "root@127.0.0.1",
                 "--port", "1")
        self.cli("ssh", "bad", "-d")
        self.cli("split-window", "-t", "ssh-bad")
        self.cli("new-window", "-t", "ssh-bad")
        self.cli("split-window", "-t", "ssh-bad:0.0", "--", "sh")
        state = json.loads(Path(self.home.name, "state.json").read_text())
        session = state["sessions"][0]
        panes = [p for w in session["windows"] for p in w["panes"]]
        self.assertEqual(len(panes), 4)
        first = panes[0]["command"]
        self.assertIn("root@127.0.0.1", first)
        ssh_panes = [p for p in panes if p["command"] == first]
        self.assertEqual(len(ssh_panes), 3)  # split + new window too
        for pane in ssh_panes:
            self.assertEqual(pane["meta"]["ssh_host"], "root@127.0.0.1")
        local = [p for p in panes if p["command"] != first]
        self.assertEqual(local[0]["command"], "sh")
        self.assertNotIn("ssh_host", local[0]["meta"])
        # the explicit "sh" split sits right after pane 0: [ssh, sh, ssh]
        for target in ("ssh-bad:0.2", "ssh-bad:1"):
            deadline, screen = time.time() + 10, ""
            while time.time() < deadline and "Enter: 다시 접속" not in screen:
                time.sleep(0.2)
                screen = self.cli("capture", "-t", target).stdout
            self.assertIn("ssh 연결이 끊겼습니다", screen, target)

    def test_prefix_split_and_new_window_while_attached_to_ssh(self):
        import fcntl
        import json
        import pty
        import select
        import struct
        import termios
        import time
        self.cli("host", "add", "bad", "--address", "root@127.0.0.1",
                 "--port", "1")
        self.cli("ssh", "bad", "-d")
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ,
                    struct.pack("HHHH", 24, 100, 0, 0))
        proc = subprocess.Popen([CROW, "attach", "-t", "ssh-bad"],
                                stdin=slave, stdout=slave, stderr=slave,
                                env=self.env)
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
        for data, wait in [(b"\x02%", 2.0), (b"\x02c", 2.0),
                           (b"\x02d", 2.0)]:
            os.write(master, data)
            drain(wait)
        proc.wait(timeout=10)
        os.close(master)
        self.assertEqual(proc.returncode, 0, out[-600:])
        state = json.loads(Path(self.home.name, "state.json").read_text())
        windows = state["sessions"][0]["windows"]
        self.assertEqual([len(w["panes"]) for w in windows], [2, 1])
        first = windows[0]["panes"][0]["command"]
        for win in windows:
            for pane in win["panes"]:
                self.assertEqual(pane["command"], first)
                self.assertEqual(pane["meta"]["ssh_host"], "root@127.0.0.1")

    def test_ssh_drop_prompts_and_disconnect_closes(self):
        import time
        self.cli("host", "add", "bad", "--address", "root@127.0.0.1",
                 "--port", "1")
        self.cli("ssh", "bad", "-d")
        deadline, screen = time.time() + 10, ""
        while time.time() < deadline and "Enter: 다시 접속" not in screen:
            time.sleep(0.2)
            screen = self.cli("capture", "-t", "ssh-bad").stdout
        self.assertIn("ssh 연결이 끊겼습니다", screen)
        self.assertIn("q: 연결 끊기", screen)
        self.assertIn("closed ssh-bad",
                      self.cli("host", "disconnect", "bad").stdout)
        self.assertNotIn("ssh-bad", self.cli("ls").stdout)
        again = self.cli("host", "disconnect", "bad", check=False)
        self.assertNotEqual(again.returncode, 0)


class HostMenuTests(unittest.TestCase):
    def test_host_menu_actions(self):
        import sys
        sys.path.insert(0, str(REPO))
        from crowcli.client import Client
        host = {"name": "mac", "address": "u@192.0.2.1"}
        client = Client(object(), reverse_data_provider=lambda: {
            "hosts": [host]})
        client._open_reverse_for_host(host)
        labels = [row["label"] for row in client._reverse_rows()]
        self.assertTrue(any("SSH 접속" in label for label in labels))
        self.assertTrue(any("리버스 에이전트" in label for label in labels))
        self.assertTrue(any("키·연결 확인" in label for label in labels))
        client.reverse_sel = 0
        result = client._reverse_activate()
        self.assertEqual(result.action, "ssh-connect")
        # 리버스 행 -> provider 단계, q는 메뉴로 돌아온다
        client._open_reverse_for_host(host)
        client.reverse_sel = 1
        client._reverse_activate()
        self.assertEqual(client.reverse_stage, "provider")
        client._reverse_key(b"q")
        self.assertEqual(client.reverse_stage, "menu")
        self.assertTrue(client.reverse_open)
        self.assertFalse(any(row["kind"] == "disconnect"
                             for row in client._reverse_rows()))

    def test_host_menu_disconnect_when_ssh_open(self):
        import sys
        sys.path.insert(0, str(REPO))
        from crowcli.client import Client
        host = {"name": "mac", "address": "u@192.0.2.1",
                "ssh_session": "ssh-mac"}
        client = Client(object(), reverse_data_provider=lambda: {
            "hosts": [host]})
        client._open_reverse_for_host(host)
        rows = client._reverse_rows()
        self.assertEqual(rows[0]["label"], "SSH 세션으로 이동")
        client.reverse_sel = 1
        self.assertEqual(rows[1]["kind"], "disconnect")
        result = client._reverse_activate()
        self.assertEqual(result.action, "host-disconnect")
        self.assertEqual(result.arg["name"], "mac")
        self.assertFalse(client.reverse_open)

    def test_key_panel_flow(self):
        import sys
        sys.path.insert(0, str(REPO))
        from crowcli.client import Client
        from crowcli.vt import Screen
        key = {"name": "work", "path": "/k/crow_work", "type": "ED25519",
               "sha256": "SHA256:abcdefghijklmnop", "managed": True,
               "origin": "관리됨", "hosts": []}
        host = {"name": "mac", "address": "u@192.0.2.1"}
        calls = []
        client = Client(object(), sidebar_data_provider=lambda: {
            "sessions": [], "hosts": [host], "keys": [key]},
            key_actions={
                "list": lambda: [key],
                "copy": lambda k: calls.append(("copy", k["name"])) or "ok",
                "delete": lambda k, f: calls.append(("delete", f)) or "gone"})
        client._winsize = lambda: (100, 30)
        client._refresh_sidebar()
        client._sidebar_chunk()
        row = next(r for r, (kind, _) in client._sidebar_rows
                   if kind == "keys")
        client._sidebar_click(row + 1 + client.TOP)
        self.assertEqual(client.reverse_stage, "keys")
        client._open_keys(key)  # picked from the key list
        self.assertEqual(client.reverse_stage, "key")
        screen = Screen(100, 30)
        screen.feed(client._reverse_chunk())
        text = "\n".join("".join(c[0] for c in r) for r in screen.grid)
        self.assertIn("SSH 키", text)
        self.assertIn("SHA256:abcdefghijklmnop", text)
        client._reverse_activate()  # copy
        self.assertEqual(calls, [("copy", "work")])
        labels = [r["label"] for r in client._reverse_rows()]
        self.assertFalse(any("설치" in label for label in labels))
        client.reverse_sel = 2  # 삭제… -> confirm -> files
        client._reverse_activate()
        self.assertEqual(client.reverse_stage, "key-delete")
        client._reverse_key(b"q")
        self.assertEqual(client.reverse_stage, "key")
        client._reverse_key(b"q")
        self.assertEqual(client.reverse_stage, "keys")
        labels = [r["label"] for r in client._reverse_rows()]
        self.assertTrue(labels[0].startswith("+ 새 키 만들기"))
        self.assertIn("관리 키", labels)
        client.reverse_sel = 0
        self.assertEqual(client._reverse_activate().action, "key-generate")
        client._open_keys(key)
        client.reverse_sel = 2
        client._reverse_activate()
        client.reverse_sel = 1
        client._reverse_activate()
        self.assertEqual(calls[-1], ("delete", True))
        self.assertEqual(client.reverse_stage, "keys")


class InputUnitTests(unittest.TestCase):
    """Alt+] and Alt+[ begin like a terminal reply. Waiting for the end of
    one that never comes held back every later key and click."""

    def setUp(self):
        from crowcli.client import Client

        class Recorder(Client):
            def __init__(self):
                self._stdin_buf, self._stdin_since = b"", 0.0
                self.got = []

            def _unit(self, unit, rects):
                self.got.append(unit)
        self.client = Recorder()

    def type(self, *chunks):
        self.client.got = []
        for chunk in chunks:
            self.client._input(chunk, {})
        return self.client.got

    def test_keys_after_alt_bracket_are_not_held_back(self):
        for key in (b"\x1b]", b"\x1b["):
            for after in (b"\r", b"\x03", b"\x02", b"\x1b[<0;10;10M"):
                self.assertEqual(self.type(key, after), [key, after])
        self.assertEqual(self.type(b"\x1b]", b"hi"), [b"\x1b]", b"h", b"i"])
        # looked like a reply until something a reply can't hold
        self.assertEqual(self.type(b"\x1b]1", b"\r"),
                         [b"\x1b]", b"1", b"\r"])

    def test_an_unfinished_start_becomes_a_key_in_time(self):
        for key in (b"\x1b", b"\x1b]", b"\x1b[", b"\x1bO"):
            self.assertEqual(self.type(key), [])
            self.assertFalse(self.client._input_overdue())
            self.client._stdin_since -= 0.06
            self.assertTrue(self.client._input_overdue())
            self.client._input(b"", {}, flush_esc=True)
            self.assertEqual(self.client.got, [key])
            self.assertFalse(self.client._input_overdue())

    def test_more_input_does_not_extend_the_wait(self):
        self.type(b"\x1b]1")
        self.client._stdin_since -= 0.6
        self.type(b"2")
        self.assertTrue(self.client._input_overdue())
        self.client._input(b"", {}, flush_esc=True)
        self.assertEqual(self.client.got, [b"\x1b]", b"1", b"2"])

    def test_split_sequences_still_arrive_whole(self):
        for whole in (b"\x1b[<35;120;40M", b"\x1b[1;5A", b"\x1bOP",
                      b"\x1b]11;rgb:0/0/0\x07", b"\x1b]11;rgb:0/0/0\x1b\\",
                      "한".encode()):
            for cut in range(1, len(whole)):
                self.assertEqual(self.type(whole[:cut], whole[cut:]),
                                 [whole])


if __name__ == "__main__":
    unittest.main()
