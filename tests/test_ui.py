"""Mouse input, the status-bar Files button / explorer, and saved hosts."""
import json
import os
from pathlib import Path
import pty
import re
import select
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest

from crowcli import theme

REPO = Path(__file__).resolve().parents[1]
CROW = str(REPO / "crow")
os.environ.setdefault("CROWCLI_NO_IME_SWITCH", "1")


class UiTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory(prefix="cch-", dir="/tmp")
        self.root = tempfile.TemporaryDirectory(prefix="ccr-", dir="/tmp")
        self.ws = tempfile.TemporaryDirectory(prefix="ccw-", dir="/tmp")
        Path(self.ws.name, "note.txt").write_text("hello explorer\n")
        Path(self.ws.name, "sub").mkdir()
        self.editor_marker = Path(self.ws.name) / "edited.txt"
        editor = Path(self.ws.name) / "fake-editor.sh"
        editor.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" >> '"
                          + str(self.editor_marker) + "'\nexec /bin/sh\n")
        editor.chmod(0o700)
        self.env = dict(os.environ, CROWCLI_HOME=self.home.name,
                        CROWCLI_SESSION_ROOT=self.root.name,
                        SHELL="/bin/sh", TERM="xterm-256color",
                        EDITOR=str(editor))

    def tearDown(self):
        subprocess.run([CROW, "kill-session", "-t", "demo"], env=self.env,
                       capture_output=True, timeout=30)
        self.home.cleanup()
        self.root.cleanup()
        self.ws.cleanup()

    def cli(self, *args, **kwargs):
        check = kwargs.pop("check", True)
        result = subprocess.run([CROW] + list(args), env=self.env,
                                capture_output=True, text=True, timeout=30)
        if check and result.returncode != 0:
            raise AssertionError("%s: %s" % (args, result.stderr))
        return result

    def attach(self, steps):
        master, slave = pty.openpty()
        import fcntl
        fcntl.ioctl(slave, termios.TIOCSWINSZ,
                    struct.pack("HHHH", 24, 80, 0, 0))
        proc = subprocess.Popen([CROW, "attach", "-t", "demo"],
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

        drain(1.5)
        for data, wait in steps:
            os.write(master, data)
            drain(wait)
        proc.wait(timeout=10)
        os.close(master)
        return out

    def test_rename_and_delete_sessions_without_leaving_crow(self):
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name)
        self.cli("new", "-d", "-s", "other", "-c", self.ws.name)
        self.cli("new", "-d", "-s", "spare", "-c", self.ws.name)
        self.addCleanup(subprocess.run, [CROW, "kill-session", "-t",
                                         "renamed"], env=self.env,
                        capture_output=True, timeout=30)
        self.addCleanup(subprocess.run, [CROW, "kill-session", "-t",
                                         "spare"], env=self.env,
                        capture_output=True, timeout=30)
        self.attach([
            (b"\x02$", 0.5),             # rename popup (prefilled "demo")
            (b"\x15renamed\r", 1.5),     # in place, no plain prompt
            (b"\x02h", 0.5),             # sidebar: 호스트 +
            (b"k", 0.2),                 # → spare
            (b"k", 0.2),                 # → other
            (b"d", 0.3), (b"y", 1.5),    # delete "other" after confirm
            (b"\x02d", 1.0),
        ])
        listing = self.cli("ls").stdout
        self.assertIn("renamed", listing)
        self.assertNotIn("demo", listing)
        self.assertNotIn("other", listing)
        self.assertIn("spare", listing)

    def test_window_tab_menu_renames_and_closes_windows(self):
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name)
        self.cli("new-window", "-t", "demo", "-c", self.ws.name)
        self.cli("new-window", "-t", "demo", "-c", self.ws.name)
        self.cli("select-window", "-t", "demo:2")
        state = json.loads((Path(self.home.name) / "state.json")
                           .read_text())
        names = [w["name"] for w in state["sessions"][0]["windows"]]
        status = " demo | %s " % state["sessions"][0]["kind"]

        def right_click(index, tabs):
            from crowcli.client import Client  # same bar layout as crow
            client = Client(object(), status_provider=lambda: status,
                            windows_provider=lambda: [
                                (n, i == 2) for i, n in enumerate(tabs)])
            client._winsize = lambda: (80, 24)
            client._bar_chunk()
            x0 = next(b[0] for b in client._tab_buttons
                      if b[2] == ("window", index))
            return ("\x1b[<2;%d;1M" % (x0 + 1)).encode()  # tab row
        self.attach([
            (right_click(0, names), 0.4),        # 0: 이동/이름/닫기
            (b"\x1b[B\r", 0.4),                  # 이름 바꾸기…
            (b"\x15first\r", 1.2),
            (right_click(1, ["first"] + names[1:]), 0.4),
            (b"\x1b[B\x1b[B\r", 0.3), (b"y", 1.5),  # 1 닫기 → 확인
            (b"\x02d", 1.0),
        ])
        state = json.loads((Path(self.home.name) / "state.json")
                           .read_text())
        session = state["sessions"][0]
        self.assertEqual([w["name"] for w in session["windows"]],
                         ["first", names[2]])
        self.assertEqual(session["active"], 1)  # still the shown window

    def test_blank_pane_gets_a_real_resize_to_repaint(self):
        # Like claude (Node): repaints only when the size really changes,
        # and its screen is blank by the time crow re-attaches.
        app = Path(self.ws.name) / "app.py"
        app.write_text(
            "import os, signal, sys, time\n"
            "last = [os.get_terminal_size(1)]\n"
            "def winch(*_):\n"
            "    size = os.get_terminal_size(1)\n"
            "    if size != last[0]:\n"
            "        sys.stdout.write('\\x1b[2J\\x1b[HDRAWN %d' % size.lines)\n"
            "        sys.stdout.flush()\n"
            "    last[0] = size\n"
            "signal.signal(signal.SIGWINCH, winch)\n"
            "while True:\n"
            "    time.sleep(0.2)\n"
            "    if os.path.exists(%r):\n"
            "        sys.stdout.write('\\x1b[2J\\x1b[H'); sys.stdout.flush()\n"
            "        os.unlink(%r)\n".replace("%r", repr(str(app) + ".clear")))
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name, "--",
                 "%s %s" % (sys.executable, app))
        self.attach([(b"\x02d", 1.0)])  # sizes the pty for this terminal
        Path(str(app) + ".clear").write_text("")
        time.sleep(0.8)  # the app wiped its screen
        out = self.attach([(b"", 1.5), (b"\x02d", 1.0)])
        self.assertIn(b"DRAWN", out)

    def test_prefix_bang_breaks_pane_into_new_window(self):
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name)
        self.cli("split-window", "-t", "demo", "-c", self.ws.name)
        before = json.loads((Path(self.home.name) / "state.json")
                            .read_text())["sessions"][0]["windows"][0]
        self.attach([(b"\x02!", 1.5), (b"echo MOVED-OK\r", 1.0),
                     (b"\x02d", 1.0)])
        session = json.loads((Path(self.home.name) / "state.json")
                             .read_text())["sessions"][0]
        self.assertEqual([len(w["panes"]) for w in session["windows"]],
                         [1, 1])
        self.assertEqual(session["active"], 1)
        moved = session["windows"][1]["panes"][0]["id"]
        self.assertIn(moved, [p["id"] for p in before["panes"]])
        # same process, still alive, now in the new window
        self.assertIn("MOVED-OK", self.cli("capture", "-t", "demo:1").stdout)

    def test_remote_style_copy_reaches_outer_terminal_once(self):
        import base64
        self.env["CROWCLI_CLIPBOARD"] = "osc52"  # never touch the real one
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name)
        payload = base64.b64encode("원격 복사 OK".encode())
        out = self.attach([
            (b"printf '\\033]52;c;%s\\007' " + payload + b"\r", 1.5),
            (b"\x02d", 1.0)])
        self.assertIn(b"\x1b]52;c;" + payload + b"\x07", out)
        again = self.attach([(b"\x02d", 1.0)])  # replay holds it: not resent
        self.assertNotIn(b"\x1b]52;", again)

    def test_closing_a_sessions_last_pane_moves_to_another_session(self):
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name)
        self.cli("new", "-d", "-s", "other", "-c", self.ws.name)
        self.addCleanup(subprocess.run, [CROW, "kill-session", "-t",
                                         "other"], env=self.env,
                        capture_output=True, timeout=30)
        out = self.attach([(b"\x02x", 0.6), (b"y", 1.5),
                           (b"echo STILL-HERE\r", 1.0), (b"\x02d", 1.0)])
        self.assertIn("세션 demo도 닫혀요".encode(), out)  # warned first
        listing = self.cli("ls").stdout
        self.assertNotIn("demo", listing)
        self.assertIn("other", listing)
        self.assertIn(b"detached from other", out)  # crow kept going
        self.assertIn("STILL-HERE", self.cli("capture", "-t",
                                             "other").stdout)

    def test_last_program_exiting_moves_to_another_session(self):
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name)
        self.cli("new", "-d", "-s", "other", "-c", self.ws.name)
        self.addCleanup(subprocess.run, [CROW, "kill-session", "-t",
                                         "other"], env=self.env,
                        capture_output=True, timeout=30)
        out = self.attach([(b"exit\r", 2.0), (b"\x02d", 1.0)])
        self.assertIn(b"detached from other", out)

    def test_switch_to_unreachable_session_stays_put(self):
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name, "--",
                 "exec /bin/sh")
        self.cli("new", "-d", "-s", "far", "-c", self.ws.name, "--",
                 "sleep 30")
        state_path = Path(self.home.name) / "state.json"
        state = json.loads(state_path.read_text())
        far = next(s for s in state["sessions"] if s["name"] == "far")
        far["kind"] = "reverse-agent"
        far["windows"][0]["meta"] = {  # nothing listens on port 1
            "provider": "claude", "client_root": self.ws.name,
            "remote_host": "127.0.0.1", "remote_ssh_port": 1,
            "bridge_remote_port": 47998,
            "remote_socket": "/tmp/crow-none/x.sock"}
        state_path.write_text(json.dumps(state))
        self.addCleanup(subprocess.run, [CROW, "kill-session", "-t", "far"],
                        env=self.env, capture_output=True, timeout=30)

        def stop_bridges():
            for path in (Path(self.home.name) / "bridges").glob("*.json"):
                try:
                    os.kill(json.loads(path.read_text())["pid"], 15)
                except (OSError, ValueError, KeyError):
                    pass
        self.addCleanup(stop_bridges)
        from crowcli.client import Client
        top = 1 + Client.TOP  # first sidebar row
        # 로컬 세션 +, demo, blank, rule, 리버스 · 127.0.0.1, far
        row = top + 5
        out = self.attach([
            (("\x1b[<0;5;%dM\x1b[<0;5;%dm" % (row, row)).encode(), 0.3),
            (b"\x1b[<35;30;10M\x1b[<35;31;10M", 6.0),  # moves meanwhile
            (b"\x02d", 1.0)])
        self.assertIn("far 연결 중".encode(), out)    # orange, not frozen
        self.assertIn("far 연결 실패".encode(), out)  # one red line
        self.assertIn(b"detached from demo", out)     # never left demo
        self.assertNotIn(b"[<35;", out)  # mouse moves never echoed
        self.assertNotIn("열기 실패".encode(), out)   # no plain screen

    def test_unreachable_remote_session_opens_a_working_one(self):
        self.cli("new", "-d", "-s", "other", "-c", self.ws.name)
        self.addCleanup(subprocess.run, [CROW, "kill-session", "-t",
                                         "other"], env=self.env,
                        capture_output=True, timeout=30)
        # its local program ends soon; the pane then stands for one
        # on a server
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name, "--", "sleep 5")
        state_path = Path(self.home.name) / "state.json"
        state = json.loads(state_path.read_text())
        demo = next(s for s in state["sessions"] if s["name"] == "demo")
        demo["last_attached"] = time.time() + 60  # the most recent one
        demo["kind"] = "reverse-agent"
        # nothing listens on port 1, so its ssh forward can't open
        demo["windows"][0]["meta"] = {
            "provider": "claude", "client_root": self.ws.name,
            "remote_host": "127.0.0.1", "remote_ssh_port": 1,
            "bridge_remote_port": 47999,
            "remote_socket": "/tmp/crow-none/x.sock"}
        state_path.write_text(json.dumps(state))

        def stop_bridges():
            for path in (Path(self.home.name) / "bridges").glob("*.json"):
                try:
                    os.kill(json.loads(path.read_text())["pid"], 15)
                except (OSError, ValueError, KeyError):
                    pass
        self.addCleanup(stop_bridges)
        # The failure is said once on the plain terminal; Enter goes on.
        out = self.attach([(b"", 4.0), (b"\r", 1.5), (b"\x02d", 1.0)])
        self.assertIn("demo 열기 실패".encode(), out)
        self.assertIn(b"detached from other", out)  # crow opened a live one
        self.assertIn("demo", self.cli("ls").stdout)  # kept for a retry

    def test_prefix_space_flips_the_split(self):
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name, "--",
                 "exec /bin/sh")
        out = self.attach([
            (b"\x02%", 1.5),                       # side by side
            (b"printf '__A%s__\\n' \"$(stty size)\"\r", 0.8),
            (b"\x02 ", 1.0),                        # now one above other
            (b"printf '__B%s__\\n' \"$(stty size)\"\r", 0.8),
            (b"\x02d", 1.0)])
        import re as re_mod
        before = re_mod.search(rb"__A(\d+) (\d+)__", out)
        after = re_mod.search(rb"__B(\d+) (\d+)__", out)
        self.assertIsNotNone(before, out[-400:])
        self.assertIsNotNone(after, out[-400:])
        rows_a, cols_a = int(before.group(1)), int(before.group(2))
        rows_b, cols_b = int(after.group(1)), int(after.group(2))
        self.assertGreater(cols_b, cols_a)  # wider
        self.assertLess(rows_b, rows_a)     # and shorter
        state = json.loads((Path(self.home.name) / "state.json").read_text())
        layout = state["sessions"][0]["windows"][0]["layout"]
        self.assertEqual(layout["split"], "h")  # kept for next attach

    def test_prefix_x_closes_pane_after_in_ui_confirm(self):
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name)
        self.cli("split-window", "-t", "demo", "-c", self.ws.name)
        self.attach([(b"\x02x", 0.5), (b"y", 1.5), (b"\x02d", 1.0)])
        state = json.loads((Path(self.home.name) / "state.json")
                           .read_text())
        self.assertEqual(len(state["sessions"][0]["windows"][0]["panes"]),
                         1)

    def test_pause_returns_on_click(self):
        master, slave = pty.openpty()
        proc = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.path.insert(0, %r); "
             "from crowcli.cli import pause; pause(); print('back')"
             % str(REPO)], stdin=slave, stdout=slave, stderr=slave)
        os.close(slave)
        out = b""
        deadline = time.time() + 5
        while b"\x1b[?1000h" not in out and time.time() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                out += os.read(master, 4096)
        os.write(master, b"\x1b[<0;10;5M")
        deadline = time.time() + 5
        while time.time() < deadline:
            if not select.select([master], [], [], 0.2)[0]:
                if proc.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(master, 4096)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
        proc.wait(timeout=5)
        os.close(master)
        self.assertIn("클릭".encode(), out)
        self.assertIn(b"back", out)
        self.assertIn(b"\x1b[?1000l", out)

    def test_double_click_copies_a_word_from_a_shell_pane(self):
        import base64
        self.env["CROWCLI_CLIPBOARD"] = "osc52"  # never touch the real one
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name)
        pane_col = 28 + 1 + 2  # sidebar 27 + divider, then 2 cells in
        click = ("\x1b[<0;%d;3M\x1b[<0;%d;3m" % (pane_col, pane_col)) \
            .encode()
        out = self.attach([
            (b"printf '\\033[2J\\033[HSELECT-ME-42 tail\\n'\r", 1.0),
            (click, 0.1), (click, 1.0),
            (b"\x02d", 1.0)])
        self.assertIn(b"\x1b]52;c;" + base64.b64encode(b"SELECT-ME-42")
                      + b"\x07", out)

    def test_saved_hosts_crud(self):
        self.cli("host", "add", "mac", "--address", "me@10.0.0.5",
                 "--port", "2222")
        listing = self.cli("hosts").stdout
        self.assertIn("mac: me@10.0.0.5", listing)
        self.assertIn("port=2222", listing)
        self.cli("host", "rm", "mac")
        self.assertIn("no saved hosts", self.cli("hosts").stdout)
        # One field is enough: the name is derived, key defaults to ssh's.
        self.cli("host", "add", "jinwoo@10.0.0.9")
        listing = self.cli("hosts").stdout
        self.assertIn("jinwoo@10.0.0.9", listing)
        self.assertIn("key=기본(자동)", listing)
        self.cli("host", "edit", "10.0.0.9", "--address", "root@10.0.0.10",
                 "--port", "2200", "--identity", "~/.ssh/other",
                 "--name", "box")
        listing = self.cli("hosts").stdout
        self.assertIn("box: root@10.0.0.10 port=2200 key=~/.ssh/other",
                      listing)
        self.cli("host", "edit", "box", "--default-port", "--default-key")
        self.assertIn("box: root@10.0.0.10 key=기본(자동)",
                      self.cli("hosts").stdout)
        self.assertNotEqual(self.cli("host", "edit", "nope", "--port", "1",
                                     check=False).returncode, 0)
        self.cli("host", "rm", "box")
        self.assertIn("no saved hosts", self.cli("hosts").stdout)

    def test_window_switch_keeps_background_screens_current(self):
        from crowcli.vt import Screen
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name, "--",
                 "echo ZERO; exec /bin/sh")
        self.cli("new-window", "-t", "demo", "-c", self.ws.name, "--",
                 "i=0; while [ $i -lt 400 ]; do i=$((i+1)); "
                 "echo tick-$i; sleep 0.05; done; exec /bin/sh")
        self.cli("select-window", "-t", "demo:0")
        out = self.attach([
            (b"\x02n", 1.0),   # window 1 (fresh replay)
            (b"\x02n", 2.0),   # back to 0; window 1 keeps ticking parked
            (b"\x02n", 0.3),   # window 1 again, served from the cache
            (b"\x02d", 1.0),
        ])
        screen = Screen(80, 24)
        # Only the frames painted after the last switch matter.
        screen.feed(out[:out.rfind(b"\x1b[?1049l")])
        text = "\n".join("".join(c[0] for c in row) for row in screen.grid)
        ticks = [int(t) for t in re.findall(r"tick-(\d+)", text)]
        self.assertTrue(ticks, text)
        # ~3.3s at 20 ticks/s: the parked screen saw the 2s it was away.
        self.assertGreater(max(ticks), 45, text)
        self.assertNotIn("ZERO", text)

    def test_window_switch_does_not_toggle_alternate_screen(self):
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name, "--",
                 "exec /bin/sh")
        self.cli("new-window", "-t", "demo", "-c", self.ws.name, "--",
                 "exec /bin/sh")
        out = self.attach([(b"\x02n", 0.8), (b"\x02n", 0.8),
                           (b"\x02d", 1.0)])
        self.assertEqual(out.count(b"\x1b[?1049h"), 1)
        self.assertEqual(out.count(b"\x1b[?1049l"), 1)  # only at detach
        self.assertTrue(out.rstrip().endswith(b"(still running)"), out[-200:])

    def test_sighup_dumps_flight_recorder(self):
        import signal
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name, "--",
                 "echo RECORDED-OUTPUT; exec /bin/sh")
        master, slave = pty.openpty()
        import fcntl
        fcntl.ioctl(slave, termios.TIOCSWINSZ,
                    struct.pack("HHHH", 24, 80, 0, 0))
        proc = subprocess.Popen([CROW, "attach", "-t", "demo"],
                                stdin=slave, stdout=slave, stderr=slave,
                                env=self.env)
        os.close(slave)
        end = time.time() + 2
        while time.time() < end:
            if select.select([master], [], [], 0.05)[0]:
                os.read(master, 65536)
        os.write(master, b"\x1b[<0;40;5M")
        time.sleep(1.0)  # let the client read it, even on a loaded box
        proc.send_signal(signal.SIGHUP)
        proc.wait(timeout=10)
        os.close(master)
        crash = Path(self.home.name) / "crash"
        outs = list(crash.glob("*.out"))
        self.assertEqual(len(outs), 1)
        self.assertIn(b"RECORDED-OUTPUT", outs[0].read_bytes())
        log = outs[0].with_suffix(".log").read_text()
        self.assertIn("reason: SIGHUP", log)
        self.assertIn("attach", log)
        self.assertIn("[<0;40;5M", log)
        self.assertEqual(oct(outs[0].stat().st_mode & 0o777), "0o600")

    def test_terminal_vanishing_dumps_flight_recorder(self):
        # A crashed terminal app closes the pty: the client sees EOF/EIO,
        # often before any SIGHUP, and must still keep the record.
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name, "--",
                 "echo VANISHED-OUTPUT; exec /bin/sh")
        master, slave = pty.openpty()
        import fcntl
        fcntl.ioctl(slave, termios.TIOCSWINSZ,
                    struct.pack("HHHH", 24, 80, 0, 0))
        proc = subprocess.Popen([CROW, "attach", "-t", "demo"],
                                stdin=slave, stdout=slave, stderr=slave,
                                env=self.env, start_new_session=True)
        os.close(slave)
        end = time.time() + 2
        while time.time() < end:
            if select.select([master], [], [], 0.05)[0]:
                os.read(master, 65536)
        os.close(master)
        proc.wait(timeout=10)
        outs = list((Path(self.home.name) / "crash").glob("*.out"))
        self.assertEqual(len(outs), 1)
        self.assertIn(b"VANISHED-OUTPUT", outs[0].read_bytes())

    def test_mouse_click_focuses_pane_and_wheel_does_not_crash(self):
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name, "--",
                 "exec /bin/sh")
        self.cli("split-window", "-t", "demo")
        click_left = b"\x1b[<0;35;5M\x1b[<0;35;5m"  # first pane (sidebar is 0-28)
        wheel_up = b"\x1b[<64;50;5M"
        out = self.attach([
            (b"seq 1 40\n", 1.2),
            (wheel_up, 0.8),
            (click_left, 0.8),
            (b"echo CLICKED_LEFT_$((3*3))\n", 1.0),
            (b"\x02d", 1.0),
        ])
        self.assertIn(b"\x1b[?1002h\x1b[?1006h", out)  # mouse reporting on
        self.assertIn(b"CLICKED_LEFT_9", out)

    def test_files_button_opens_explorer_and_file_in_editor_pane(self):
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name, "--",
                 "exec /bin/sh")
        click_files = b"\x1b[<0;10;1M\x1b[<0;10;1m"  # after " Hosts "
        out = self.attach([
            (click_files, 1.2),
            (b"\x1b[B\x1b[B\x1b[B", 0.8),   # .., sub/, fake-editor.sh -> note.txt
            (b"\r", 2.0),            # open file in an editor pane
            (b"\x02d", 1.0),
        ])
        self.assertIn(" Files ".encode(), out)
        self.assertIn("↻".encode(), out)  # the Files panel's header
        self.assertIn(b"note.txt", out)
        self.assertTrue(self.editor_marker.exists(),
                        "file was not opened in the editor pane")
        self.assertIn("note.txt", self.editor_marker.read_text())
        self.assertIn("2 pane(s)", self.cli("ls").stdout)

    def test_popup_closed_with_esc_leaves_no_trace(self):
        from crowcli.vt import Screen
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name, "--",
                 "seq 1 40; exec /bin/sh")
        out = self.attach([
            (b"\x1b[<2;5;4M", 0.8),  # right-click the session: popup
            (b"\x1b", 1.0),          # a lone Esc closes it
            (b"\x02d", 1.0),
        ])
        screen = Screen(80, 24)
        screen.feed(out[:out.rindex(b"\x1b[?1049l")]
                    if b"\x1b[?1049l" in out else out)
        text = "\n".join("".join(c[0] for c in row) for row in screen.grid)
        self.assertIn("세션 삭제".encode(), out)  # it was shown
        self.assertNotIn("세션 삭제", text)       # and is gone

    def test_reverse_panel_starts_agent_and_switches(self):
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name, "--",
                 "exec /bin/sh")
        click_bar = b"\x1b[<0;15;24M\x1b[<0;15;24m"  # old [리버스] spot
        out = self.attach([
            (click_bar, 0.6),
            (b"\x02a", 1.2),
            (b"\x02d", 1.0),
        ])
        self.assertIn("리버스".encode(), out)
        self.assertIn(" 호스트".encode(), out)  # sidebar section
        self.assertIn("저장된 호스트가 없습니다".encode(), out)
        self.assertNotIn("로컬 샌드박스 실행".encode(), out)
        # The local fake-agent flow lives on the CLI (--local), not the UI.
        self.cli("reverse-agent", "--local", "--provider", "fake",
                 "-s", "agent-fake", "-d", "--dir", self.ws.name)
        captured = b""
        deadline = time.time() + 10
        while time.time() < deadline and \
                b"client workspace is" not in captured:
            captured = subprocess.run(
                [CROW, "capture", "-t", "agent-fake"], env=self.env,
                capture_output=True, timeout=30).stdout
            time.sleep(0.2)
        self.assertIn(b"client workspace is", captured)
        target = Path(self.ws.name) / "reverse-agent-was-here.txt"
        deadline = time.time() + 10
        while not target.exists() and time.time() < deadline:
            time.sleep(0.1)
        self.assertTrue(target.exists())
        self.assertIn("agent-fake", self.cli("ls").stdout)
        subprocess.run([CROW, "kill-session", "-t", "agent-fake"],
                       env=self.env, capture_output=True, timeout=30)

    def test_prefix_e_toggles_explorer(self):
        self.cli("new", "-d", "-s", "demo", "-c", self.ws.name, "--",
                 "exec /bin/sh")
        out = self.attach([
            (b"\x02e", 1.2),
            (b"q", 0.8),
            (b"\x02d", 1.0),
        ])
        self.assertIn("↻".encode(), out)  # the Files panel's header
        self.assertIn(b"sub/", out)


if __name__ == "__main__":
    unittest.main()


class FailureDisplayTests(unittest.TestCase):
    """Failures must be visible: reason in the sidebar, red, with a notice."""

    def test_probe_error_classification(self):
        from crowcli.client import Client
        cases = {
            "Permission denied (publickey).": "연결 실패 (인증 오류)",
            "Host key verification failed.": "연결 실패 (호스트 키)",
            "ssh: connect to host x: Operation timed out": "연결 실패 (시간 초과)",
            "Could not resolve hostname x": "연결 실패 (주소 확인 불가)",
            "Connection refused": "연결 실패 (연결 거부)",
            "whatever": "연결 실패",
        }
        for stderr, expected in cases.items():
            self.assertEqual(Client.classify_probe_error(stderr), expected)

    def test_focus_colours_only_the_focused_panes_edge(self):
        from crowcli.client import Client, compute_rects
        from crowcli.vt import Screen
        client = Client(object())
        client._winsize = lambda: (80, 24)
        tree = {"split": "v", "ratio": 0.5,
                "a": {"leaf": "a"}, "b": {"leaf": "b"}}
        rects = compute_rects(tree, {"a": {}, "b": {}}, *client._area())
        left_edge = rects["a"][0] + rects["a"][2]  # a's own line
        right_edge = rects["b"][0] - 1              # b's own line
        self.assertEqual(right_edge - left_edge, 1)  # two lines, 2 cells

        def colours(active):
            client.active_id = active
            screen = Screen(80, 24)
            screen.feed(client._borders(rects))
            row = screen.grid[5]
            return row[left_edge][1][0], row[right_edge][1][0]

        accent = ("p", 98)
        self.assertEqual(colours("a"), (accent, ("p", 245)))
        self.assertEqual(colours("b"), (("p", 245), accent))

    def test_sidebar_shows_failure_in_red_with_notice(self):
        from crowcli.client import Client
        client = Client(
            object(),
            sidebar_data_provider=lambda: {
                "sessions": [{"name": "agent-claude",
                              "status": "연결 실패", "current": False}],
                "hosts": [{"name": "mac", "address": "u@bad"}]},
            notice_provider=lambda: "리버스 시작 실패: 인증 오류")
        out = client._sidebar_chunk()
        self.assertIn("✗ 실패".encode(), out)  # the session's state
        self.assertNotIn("확인 중".encode(), out)  # hosts carry none
        # No red block in the sidebar: a failure is one red line in the
        # closing rule, for a few seconds.
        self.assertNotIn(theme.besc(theme.ALERT), out)
        self.assertNotIn("리버스 시작 실패".encode(), out)
        rule = client._rule_chunk()
        self.assertIn(theme.besc(theme.ERR) + " ✗ 리버스 시작 실패".encode(),
                      rule)
        client._notice_seen = (client._notice_seen[0], time.time() - 60)
        self.assertNotIn("리버스 시작 실패".encode(), client._rule_chunk())
        # A failed session is red text on the normal sidebar.
        state_row = re.search("\x1b\\[([\\d;]*)m✗ 실패".encode(), out)
        self.assertEqual(state_row.group(1), theme.ERR.encode())


class HelpPopupTests(unittest.TestCase):
    def test_prefix_question_opens_popup_and_any_key_closes(self):
        from crowcli.client import Client
        from crowcli.vt import Screen
        client = Client(object())
        client._winsize = lambda: (100, 30)
        self.assertIsNone(client._input(b"\x02?", {}))  # stays attached
        self.assertTrue(client.help_open)
        client._help_opened_at = 0  # skip the pop-in
        screen = Screen(100, 30)
        screen.feed(client._help_chunk())
        text = "\n".join("".join(c[0] for c in row) for row in screen.grid)
        self.assertIn("crow-cli 단축키", text)
        self.assertIn("좌우로 분할", text)
        self.assertIn("아무 키나 누르면 닫힘", text)
        client._input(b"\x1b[<0;5;5m", {})  # mouse release: still open
        self.assertTrue(client.help_open)
        self.assertIsNone(client._input(b"q", {}))  # swallowed, not sent
        self.assertFalse(client.help_open)


class HostFormTests(unittest.TestCase):
    def make_client(self, saved):
        from crowcli.client import Client

        def save(address, port, identity, original=None, name=None):
            if port == "0":
                raise ValueError("포트는 1~65535 사이 숫자여야 해요")
            saved.append((address, port, identity) +
                         ((original,) if original else ()) +
                         ((name,) if name else ()))
            return {"name": name or original or "box", "address": address}

        def delete(host):
            saved.append(("deleted", host["name"]))
            return "%s 삭제함" % host["name"]
        client = Client(object(), host_form={
            "keys": lambda: [("~/.ssh/id_ed25519", "/k/id_ed25519")],
            "derive": lambda a: "box", "save": save, "delete": delete})
        client._winsize = lambda: (100, 30)
        client._toggle_reverse = lambda: setattr(
            client, "reverse_open", not client.reverse_open)
        return client

    def test_form_saves_and_opens_host_menu(self):
        from crowcli.vt import Screen
        saved = []
        client = self.make_client(saved)
        client._open_host_form()
        client.form["opened"] = 0
        for unit in [b"r", b"o", b"o", b"t", b"@", b"b", b"x", b"\x7f",
                     b"o", b"x", b"\t", b"\t", b"a", b"0", b"\t",
                     b"\x1b[C"]:
            self.assertIsNone(client._input(unit, {}))
        screen = Screen(100, 30)
        screen.feed(client._form_chunk())
        text = "\n".join("".join(c[0] for c in row) for row in screen.grid)
        self.assertIn("호스트 추가", text)
        self.assertIn("root@box", text)
        self.assertIn("id_ed25519", text)
        client._input(b"\r", {})
        self.assertEqual(saved, [])  # port "0" rejected, form stays
        self.assertIn("1~65535", client.form["error"])
        client.form["port"] = "2222"
        client._input(b"\r", {})
        self.assertEqual(saved, [("root@box", "2222", "/k/id_ed25519")])
        self.assertIsNone(client.form)
        self.assertTrue(client.reverse_open)
        self.assertEqual(client.reverse_stage, "menu")

    def pick(self, client, kind):
        rows = client._reverse_rows()
        client.reverse_sel = [r["kind"] for r in rows].index(kind)
        return client._input(b"\r", {})

    def test_edit_prefills_and_keeps_name(self):
        from crowcli.vt import Screen
        saved = []
        client = self.make_client(saved)
        host = {"name": "mac", "address": "me@10.0.0.5", "port": 2222,
                "identity": "/k/id_ed25519"}
        client._open_reverse_for_host(host)
        self.pick(client, "host-edit")
        self.assertEqual((client.form["address"], client.form["port"]),
                         ("me@10.0.0.5", "2222"))
        self.assertEqual(client.form["keys"][client.form["key"]][1],
                         "/k/id_ed25519")
        client.form["opened"] = 0
        screen = Screen(100, 30)
        screen.feed(client._form_chunk())
        text = "\n".join("".join(c[0] for c in row) for row in screen.grid)
        self.assertIn("호스트 수정", text)
        self.assertIn("mac", text)
        self.assertEqual(client.form["name"], "mac")
        client._input(b"\x7f", {})
        client._input(b"6", {})
        client._input(b"\r", {})
        self.assertEqual(saved, [("me@10.0.0.6", "2222", "/k/id_ed25519",
                                  "mac", "mac")])
        self.assertEqual(client.reverse_stage, "menu")
        self.assertEqual(client._pending_host["name"], "mac")

    def test_alias_field(self):
        from crowcli.vt import Screen
        saved = []
        client = self.make_client(saved)
        client._open_host_form()
        client.form["opened"] = 0
        client._input(b"root@10.0.0.5\t", {})
        screen = Screen(100, 30)
        screen.feed(client._form_chunk())
        text = "\n".join("".join(c[0] for c in row) for row in screen.grid)
        self.assertIn("별칭", text)
        self.assertIn("box (주소에서 자동)", text)
        client._input("회사 서버".encode(), {})  # spaces are dropped
        client._input(b"\r", {})
        self.assertEqual(saved, [("root@10.0.0.5", "", None, "회사서버")])
        self.assertEqual(client._pending_host["name"], "회사서버")

    def test_caret_moves_and_edits_mid_text(self):
        from crowcli.vt import Screen
        client = self.make_client([])
        client._open_host_form()
        client.form["opened"] = 0
        for unit in [b"r", b"x", b"t", b"@", b"b", b"x"] + [b"\x1b[D"] * 5 \
                + [b"\x1b[3~", b"o", b"o"]:
            client._input(unit, {})
            self.assertTrue(client._focus_dirty)  # repaint right away
        self.assertEqual(client.form["address"], "root@bx")
        self.assertEqual(client.form["caret"]["address"], 3)
        client._input(b"\x7f", {})
        client._input(b"o", {})
        self.assertEqual(client.form["address"], "root@bx")
        client._input(b"\x1b[F", {})
        for _ in range(2):
            client._input(b"\x7f", {})
        client._input(b"x", {})
        self.assertEqual(client.form["address"], "root@x")
        client.form["address"] = "root@bx"
        client.form["caret"]["address"] = 7
        client._input(b"\x01", {})  # ^A, then backspace at 0 is a no-op
        client._input(b"\x7f", {})
        client._input(b"\x1b[C", {})
        client._input(b"\x7f", {})
        self.assertEqual(client.form["address"], "oot@bx")
        client._input(b"\x1b[F", {})
        client._input(b"!", {})
        self.assertEqual(client.form["address"], "oot@bx!")
        client._input(b"\x1b[H", {})
        client._input(b"\x1b[C", {})
        screen = Screen(100, 30)
        screen.feed(client._form_chunk())
        row, col = client.form["cursor"]
        cells = [c[0] for c in screen.grid[row - 1]]
        self.assertEqual("".join(cells[col - 1:col + 5]), "ot@bx!")
        # A click lands the caret under the pointer.
        click = ("\x1b[<0;%d;%dM" % (col + 3, row)).encode()
        client._input(click, {})
        self.assertEqual(client.form["caret"]["address"], 4)

    def test_long_address_scrolls_to_caret(self):
        from crowcli.vt import Screen
        client = self.make_client([])
        client._open_host_form()
        client.form["opened"] = 0
        long = "user@" + "a" * 80 + ".example.com"
        client._input(long.encode(), {})
        screen = Screen(100, 30)
        screen.feed(client._form_chunk())
        row, col = client.form["cursor"]
        cells = [c[0] for c in screen.grid[row - 1]]
        self.assertTrue("".join(cells[:col - 1]).endswith("example.com"))
        client._input(b"\x01", {})
        screen = Screen(100, 30)
        screen.feed(client._form_chunk())
        row, col = client.form["cursor"]
        cells = [c[0] for c in screen.grid[row - 1]]
        self.assertEqual("".join(cells[col - 1:col + 4]), "user@")

    def test_edit_keeps_unlisted_key(self):
        client = self.make_client([])
        client._open_host_form({"name": "mac", "address": "a@b",
                                "identity": "~/.ssh/custom"})
        self.assertEqual(client.form["keys"][client.form["key"]],
                         ("custom", "~/.ssh/custom"))

    def test_delete_asks_then_removes(self):
        saved = []
        client = self.make_client(saved)
        client._flash = lambda text: saved.append(("flash", text))
        client._open_reverse_for_host({"name": "mac", "address": "a@b"})
        self.pick(client, "host-delete")
        self.assertEqual(client.reverse_stage, "host-delete")
        self.pick(client, "host-delete-no")
        self.assertEqual(client.reverse_stage, "menu")
        self.assertEqual(saved, [])
        self.pick(client, "host-delete")
        self.pick(client, "host-delete-yes")
        self.assertEqual(saved, [("deleted", "mac"), ("flash", "mac 삭제함")])
        self.assertFalse(client.reverse_open)
        self.assertIsNone(client._pending_host)

    def test_escape_cancels_and_empty_address_is_refused(self):
        saved = []
        client = self.make_client(saved)
        client._open_host_form()
        client._input(b"\r", {})
        self.assertIn("주소", client.form["error"])
        client._input(b"", {}, flush_esc=True)  # nothing buffered
        client._input(b"\x1b", {})
        client._input(b"", {}, flush_esc=True)
        self.assertIsNone(client.form)
        self.assertEqual(saved, [])

    def test_cancel_targets_button_hint_and_outside(self):
        from crowcli.vt import Screen

        def find(client, word, bottom=False):
            screen = Screen(100, 30)
            screen.feed(client._form_chunk())
            rows = range(29, -1, -1) if bottom else range(30)
            for y in rows:
                cols = [c[0] for c in screen.grid[y]]
                for x in range(len(cols)):
                    if "".join(cols[x:x + len(word)]) == word:
                        return x + 1, y + 1
            self.fail(word)

        def click(client, x, y):
            client._input(("\x1b[<0;%d;%dM" % (x, y)).encode(), {})

        for word, bottom in (("취", False), ("Esc", True)):
            client = self.make_client([])
            client._open_host_form()
            client.form["opened"] = 0
            click(client, *find(client, word, bottom))
            self.assertIsNone(client.form, word)
        client = self.make_client([])
        client._open_host_form()
        client.form["opened"] = 0
        client._form_chunk()
        self.assertTrue(client.form["full"])
        self.assertFalse(client._form_animating())
        click(client, 50, 15)  # inside, not on a target: stays open
        self.assertIsNotNone(client.form)
        click(client, 2, 2)
        self.assertIsNone(client.form)


class SidebarKeyboardTests(unittest.TestCase):
    def setUp(self):
        from unittest import mock
        from crowcli import imswitch
        patcher = mock.patch.multiple(imswitch, to_latin=lambda: None,
                                      restore=lambda _id: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_client(self):
        from crowcli.client import Client
        self.hosts = [{"name": "mac", "address": "u@192.0.2.1"},
                      {"name": "집", "address": "me@192.0.2.2"}]
        client = Client(object(), sidebar_data_provider=lambda: {
            "sessions": [{"name": "main", "current": True},
                         {"name": "work"}],
            "hosts": list(self.hosts), "keys": []},
            host_form={"keys": lambda: [], "derive": lambda a: a,
                       "save": None, "delete": None})
        client._winsize = lambda: (100, 30)
        client._toggle_reverse = lambda: setattr(
            client, "reverse_open", not client.reverse_open)
        client._refresh_sidebar()
        self.addCleanup(setattr, Client, "sidebar_open", Client.sidebar_open)
        return client

    def press(self, client, *units):
        result = None
        for unit in units:
            client._sidebar_chunk()  # the loop repaints between keys
            result = client._input(unit, {})
        client._sidebar_chunk()
        return result

    def highlighted(self, client):
        import re
        chunk = client._sidebar_chunk().decode()
        return [text.strip() for text in re.findall(
            "\x1b\\[\\d+;1H" + re.escape(theme.esc(theme.SELECTED))
            + "([^\x1b]*)", chunk)]

    def test_prefix_h_focuses_first_host_and_moves(self):
        client = self.make_client()
        self.press(client, b"\x02", b"h")
        self.assertTrue(client.sidebar_focus)
        self.assertEqual(self.highlighted(client), ["mac"])
        self.press(client, b"j", b"j")
        self.assertEqual(self.highlighted(client), ["SSH 키 관리…"])
        self.press(client, b"\x1b[A")
        self.assertEqual(self.highlighted(client)[0], "집")
        self.assertIn("Esc 나가기", client._bar_text()[1])
        self.press(client, b"\r")  # the host's popup, like a session's
        self.assertEqual(client.menu["title"], "집")
        self.assertEqual(client.menu["x"], client._sidebar_span()[1] + 1)
        self.press(client, b"q")  # closing it lands back here
        self.assertIsNone(client.menu)
        self.assertTrue(client.sidebar_focus)
        self.press(client, b"\x1b")
        client._input(b"", {}, flush_esc=True)
        self.assertFalse(client.sidebar_focus)

    def test_host_popup_runs_an_agent_or_connects(self):
        client = self.make_client()
        self.press(client, b"\x02", b"h", b"\r")
        labels = [i.get("label") for i in client.menu["items"]]
        self.assertIn("리버스 에이전트 실행 →", labels)
        self.assertFalse(any("설치" in (l or "") for l in labels))
        index = labels.index("리버스 에이전트 실행 →")
        self.assertIsNone(client._menu_activate(index))
        self.assertTrue(client.reverse_open)
        self.assertEqual(client.reverse_stage, "provider")
        self.assertEqual(client._pending_host["name"], "mac")
        client.reverse_open = False
        client._host_menu(self.hosts[0], 30, 5)
        result = client._menu_activate(0)
        self.assertEqual((result.action, result.arg["name"]),
                         ("ssh-connect", "mac"))

    def test_host_shortcuts_and_session_switch(self):
        client = self.make_client()
        self.press(client, b"\x02", b"h", b"e")
        self.assertEqual(client.form["edit"], "mac")
        client._close_host_form()
        self.press(client, b"d")
        self.assertEqual(client.reverse_stage, "host-delete")
        self.assertEqual(client._pending_host["name"], "mac")
        self.press(client, b"q", b"q")  # confirm -> host menu -> closed
        self.assertFalse(client.reverse_open)
        self.assertEqual(self.press(client, b"s").arg["name"], "mac")
        self.press(client, b"a")
        self.assertIsNone(client.form["edit"])
        client._close_host_form()
        self.press(client, b"k")  # up onto the hosts title and its +
        self.assertEqual(self.highlighted(client), ["호스트"])
        result = self.press(client, b"k", b"\r")
        self.assertEqual(result.action, "switch-session")
        self.assertEqual(result.arg, "work")
        # Korean IME keys map to the same commands.
        self.press(client, "ㅓ".encode(), "ㅓ".encode())
        self.assertEqual(self.highlighted(client)[0], "mac")

    def test_new_session_item_uses_active_folder(self):
        client = self.make_client()
        client.explorer_root_provider = lambda _pane: "/tmp/proj"
        # mac -> 호스트 + -> work -> main -> 로컬 세션 +
        self.press(client, b"\x02", b"h", b"k", b"k", b"k", b"k")
        self.assertEqual(self.highlighted(client), ["로컬 세션"])
        result = self.press(client, b"\r")
        self.assertEqual(result.action, "new-session")
        self.assertEqual(result.arg, "/tmp/proj")
        self.assertFalse(client.sidebar_focus)

    def test_new_local_session_named_after_folder(self):
        from unittest import mock
        from crowcli import cli, registry
        with tempfile.TemporaryDirectory(prefix="cch-", dir="/tmp") as home, \
                tempfile.TemporaryDirectory(prefix="my proj", dir="/tmp") \
                as folder, \
                mock.patch.object(cli, "spawn_window", lambda win: None), \
                mock.patch.dict(os.environ, CROWCLI_HOME=home):
            first = cli.with_registry(
                lambda reg: cli.new_local_session(reg, folder))
            second = cli.with_registry(
                lambda reg: cli.new_local_session(reg, folder))
            base = os.path.basename(folder).replace(" ", "-")
            self.assertEqual((first, second), (base, base + "-2"))
            session = registry.load_registry().find(second)
            self.assertEqual(session["kind"], "local")
            pane = registry.active_pane(session["windows"][0])
            self.assertEqual(pane["cwd"], folder)

    def test_deleted_host_keeps_selection_in_range(self):
        client = self.make_client()
        self.press(client, b"\x02", b"h", b"j")
        self.hosts.pop()
        client._sidebar_at = 0.0
        client._refresh_sidebar()
        self.assertEqual(self.highlighted(client)[0], "SSH 키 관리…")

    def test_plus_on_a_title_is_the_only_click_target(self):
        client = self.make_client()
        client._sidebar_chunk()
        row = next(r for r, a in client._sidebar_rows
                   if a[0] == "new-session") + 1 + client.TOP
        content = client._sidebar_span()[0]
        self.assertIsNone(client._sidebar_click(row, 3))  # on the title
        result = client._sidebar_click(row, content - 1)  # on the +
        self.assertEqual(result.action, "new-session")
        host_row = next(r for r, a in client._sidebar_rows
                        if a[0] == "add-host") + 1 + client.TOP
        self.assertIsNone(client._sidebar_click(host_row, 4))
        self.assertIsNone(client.form)
        client._sidebar_click(host_row, content - 1)
        self.assertIsNotNone(client.form)  # the add-host form

    def test_pane_click_leaves_sidebar(self):
        client = self.make_client()
        self.press(client, b"\x02", b"h")
        client._input(b"\x1b[<0;60;5M", {})
        self.assertFalse(client.sidebar_focus)


class FlipSplitTests(unittest.TestCase):
    def test_flips_only_the_split_the_pane_sits_in(self):
        from crowcli.client import Client
        saved = []
        client = Client(object(), layout_saver=lambda wid, layout:
                        saved.append(json.dumps(layout)))
        client._window = {"id": "w", "layout": {
            "split": "v", "ratio": 0.4, "a": {"leaf": "p1"},
            "b": {"split": "h", "ratio": 0.5, "a": {"leaf": "p2"},
                  "b": {"leaf": "p3"}}}}
        client.active_id = "p3"
        self.assertIsNone(client._input(b"\x02", {}))
        self.assertIsNone(client._input(b" ", {}))
        layout = client._window["layout"]
        self.assertEqual((layout["split"], layout["b"]["split"]),
                         ("v", "v"))  # p3's own split only
        self.assertEqual(layout["ratio"], 0.4)
        self.assertEqual(len(saved), 1)
        self.assertTrue(client._flip_split("p1"))  # the outer one
        self.assertEqual(client._window["layout"]["split"], "h")
        client._window = {"id": "w", "layout": {"leaf": "p1"}}
        self.assertFalse(client._flip_split("p1"))  # nothing to flip


class ReverseFolderTests(unittest.TestCase):
    """C-b f / right-click on a reverse pane opens a folder popup that
    asks attach to restart the agent elsewhere."""

    def setUp(self):
        from crowcli.client import Client, PaneRuntime
        self.ws = tempfile.TemporaryDirectory(prefix="ccw-", dir="/tmp")
        self.addCleanup(self.ws.cleanup)
        self.root = os.path.realpath(self.ws.name)
        for name in ("alpha", "alps", "beta", ".hidden"):
            Path(self.root, name).mkdir()
        Path(self.root, "alpha", "deep").mkdir()
        Path(self.root, "file.txt").write_text("x")
        self.client = Client(object())
        self.client._winsize = lambda: (100, 30)
        agent = PaneRuntime({"id": "r", "name": "pane0", "cwd": "/tmp",
                             "meta": {"client_root": self.root,
                                      "provider": "claude"}}, {"meta": {}})
        plain = PaneRuntime({"id": "s", "name": "pane1", "cwd": "/tmp",
                             "meta": {}}, {"meta": {}})
        self.client.runtimes = [agent, plain]
        self.client.active_id = "r"

    def type(self, *units):
        result = None
        for unit in units:
            result = self.client._input(unit, {})
        return result

    def screen_text(self):
        from crowcli.vt import Screen
        self.client.form["opened"] = 0
        screen = Screen(100, 30)
        screen.feed(self.client._form_chunk())
        return "\n".join("".join(c[0] for c in row) for row in screen.grid)

    def test_prefix_f_lists_subfolders_and_restarts_in_picked_one(self):
        self.type(b"\x02", b"f")
        form = self.client.form
        self.assertEqual(form["kind"], "folder")
        text = self.screen_text()
        self.assertIn("리버스 작업 폴더", text)
        self.assertIn("alpha/", text)
        self.assertIn("beta/", text)
        self.assertNotIn(".hidden", text)
        self.assertNotIn("file.txt", text)
        self.type(b"a", b"l", b"\t")  # alpha, alps → common "alp"
        self.assertTrue(form["path"].endswith("/alp"))
        self.type(b"h", b"\t")  # unique → descend
        self.assertTrue(form["path"].endswith("/alpha/"))
        self.assertIn("deep/", self.screen_text())
        result = self.type(b"\r")
        self.assertEqual(result.action, "reverse-folder")
        self.assertEqual(result.arg,
                         ("r", os.path.join(self.root, "alpha")))
        self.assertIsNone(self.client.form)

    def test_arrows_pick_and_errors_keep_popup(self):
        self.type(b"\x02", b"f")
        self.assertIsNone(self.type(b"\r"))  # same folder
        self.assertIn("같아요", self.client.form["error"])
        self.type(b"\x1b[B", b"\x1b[B", b"\r")  # 2nd entry: alps
        self.assertTrue(self.client.form["path"].endswith("/alps/"))
        self.type(b"\x17", b"n", b"o", b"p", b"e")  # ^W drops "alps/"
        self.assertTrue(self.client.form["path"].endswith(
            os.path.basename(self.root) + "/nope"))
        self.assertIsNone(self.type(b"\r"))
        self.assertIn("폴더가 아니에요", self.client.form["error"])
        self.client._input(b"\x1b", {}, flush_esc=True)
        self.assertIsNone(self.client.form)

    def test_relative_path_is_from_current_folder(self):
        self.type(b"\x02", b"f", b"\x15")  # ^U clears the prefilled path
        result = self.type(b"b", b"e", b"t", b"a", b"\r")
        self.assertEqual(result.arg, ("r", os.path.join(self.root, "beta")))

    def test_pane_menu_switches_the_agent(self):
        agent = self.client.runtimes[0]
        self.assertEqual(self.client._provider_choices(agent), [])  # local
        agent.pane["meta"]["remote_host"] = "me@box"
        self.client._pane_menu("r", 40, 5)
        labels = [i["label"] for i in self.client.menu["items"]]
        index = labels.index("에이전트 바꾸기…")
        self.assertIsNone(self.client._menu_activate(index))
        labels = [i["label"] for i in self.client.menu["items"]]
        self.assertEqual(labels[0], "지금: claude")
        self.assertNotIn("claude (새 대화)", labels)
        result = self.client._menu_activate(labels.index("codex (새 대화)"))
        self.assertEqual((result.action, result.arg),
                         ("reverse-provider", ("r", "codex")))
        self.client._pane_menu("s", 40, 5)  # a plain pane: no such item
        self.assertNotIn("에이전트 바꾸기…",
                         [i["label"] for i in self.client.menu["items"]])

    def test_right_click_opens_pane_menu_with_folder_item(self):
        x = self.client._area()[0]
        rects = {"r": (x, 0, 30, 20), "s": (x + 31, 0, 30, 20)}
        self.client._input(("\x1b[<2;%d;5M" % (x + 40)).encode(), rects)
        self.assertEqual(self.client.active_id, "s")
        labels = [i["label"] for i in self.client.menu["items"]]
        self.assertIn("좌우로 분할", labels)
        self.assertNotIn("작업 폴더 바꾸기…", labels)
        self.client._input(b"\x1b", {}, flush_esc=True)
        self.assertIsNone(self.client.menu)
        self.client._input(("\x1b[<2;%d;5M" % (x + 5)).encode(), rects)
        self.assertEqual(self.client.active_id, "r")
        items = self.client.menu["items"]
        self.assertEqual([i["label"] for i in items[:2]],
                         ["작업 폴더", self.client._tilde(self.root)])
        self.assertTrue(items[1]["info"])
        self.assertEqual(items[self.client.menu["sel"]]["label"],
                         "좌우로 분할")  # the folder rows aren't picked
        self.client._menu_chunk()
        hit = next(h for h in self.client.menu["hits"]
                   if self.client.menu["items"][h[3]]["label"]
                   == "작업 폴더 바꾸기…")
        self.client._input(("\x1b[<2;%d;5m" % (x + 5)).encode(), rects)
        self.assertIsNotNone(self.client.menu)  # release: ignored
        self.client._input(("\x1b[<0;%d;%dM" % (hit[1], hit[0])).encode(),
                           rects)
        self.assertIsNone(self.client.menu)
        self.assertEqual(self.client.form["kind"], "folder")
        self.assertEqual(self.client.form["pane"], "r")

    def test_prefix_f_on_plain_pane_only_flashes(self):
        self.client.active_id = "s"
        self.type(b"\x02", b"f")
        self.assertIsNone(self.client.form)
        self.assertIn("리버스", self.client._paste_msg[0])


class MouseMenuTests(unittest.TestCase):
    """Right-click menus, rename prompts, bar buttons, panel clicks,
    divider drags and clickable crow prompts."""

    def setUp(self):
        from unittest import mock
        from crowcli import imswitch
        from crowcli.client import Client, PaneRuntime
        patcher = mock.patch.multiple(imswitch, to_latin=lambda: None,
                                      restore=lambda _id: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(setattr, Client, "sidebar_open", Client.sidebar_open)
        self.sent = []
        sent = self.sent

        class Conn(object):
            def send(self, kind, data):
                sent.append(data)

            def send_size(self, cols, rows):
                pass
        self.saved_layouts = []
        client = Client(object(), sidebar_data_provider=lambda: {
            "sessions": [{"name": "main", "current": True},
                         {"name": "work"}],
            "hosts": [], "keys": []},
            windows_provider=lambda: [("main", True)],
            layout_saver=lambda wid, layout: self.saved_layouts.append(
                (wid, json_copy(layout))))
        client._winsize = lambda: (100, 30)
        client._session_name = "main"
        client._window = {
            "id": "w", "name": "main", "meta": {}, "active_pane": 0,
            "layout": {"split": "v", "ratio": 0.5,
                       "a": {"leaf": "p1"}, "b": {"leaf": "p2"}},
            "panes": [{"id": "p1", "name": "pane0", "meta": {}},
                      {"id": "p2", "name": "pane1", "meta": {}}]}
        client.runtimes = [PaneRuntime(p, client._window)
                           for p in client._window["panes"]]
        for runtime in client.runtimes:
            runtime.conn = Conn()
        client.active_id = "p1"
        client._refresh_sidebar()
        self.client = client

    def press(self, *units, **kw):
        result = None
        for unit in units:
            self.client._sidebar_chunk()
            if self.client.menu is not None:
                self.client._menu_chunk()
            if self.client.form is not None:
                self.client.form["opened"] = 0
                self.client._form_chunk()
            result = self.client._input(unit, kw.get("rects", {}))
        return result

    def click_menu(self, label, rects=None):
        self.client._menu_chunk()
        row, x0, _x1, _index = next(
            h for h in self.client.menu["hits"]
            if self.client.menu["items"][h[3]]["label"] == label)
        return self.press(("\x1b[<0;%d;%dM" % (x0, row)).encode(),
                          rects=rects or {})

    def test_pane_menu_split_and_kill_confirm(self):
        rects = self.client._rects()
        x, y, w, h = rects["p2"]
        result = self.press(("\x1b[<2;%d;%dM" % (x + 3, y + 3)).encode(),
                            rects=rects)
        self.assertIsNone(result)
        self.assertEqual(self.client.active_id, "p2")
        result = self.click_menu("좌우로 분할", rects)
        self.assertEqual((result.action, result.arg), ("split-v", "p2"))
        self.press(("\x1b[<2;%d;%dM" % (x + 3, y + 3)).encode(), rects=rects)
        self.assertIsNone(self.click_menu("pane 닫기…", rects))
        self.assertTrue(self.client.menu["confirm"])
        self.assertIsNone(self.click_menu("취소", rects))
        self.assertIsNone(self.client.menu)

    def test_prefix_m_opens_the_pane_menu(self):
        # for terminals whose own right-click menu covers crow's (Orca)
        rects = self.client._rects()
        self.press(b"\x02", b"m", rects=rects)
        self.assertIsNotNone(self.client.menu)
        result = self.click_menu("좌우로 분할", rects)
        self.assertEqual((result.action, result.arg),
                         ("split-v", self.client.active_id))

    def test_prefix_x_confirms_in_place(self):
        rects = self.client._rects()
        self.press(b"\x02", b"x", rects=rects)
        self.assertIn("pane0", self.client.menu["title"])
        result = self.press(b"y", rects=rects)
        self.assertEqual((result.action, result.arg),
                         ("kill-pane", ("p1", True)))

    def test_rename_window_prompt_validates(self):
        self.press(b"\x02", b",")
        self.assertEqual(self.client.form["value"], "main")
        self.press(b"\x15", *[c.encode() for c in "my win"])
        self.assertIsNone(self.press(b"\r"))
        self.assertIn("공백", self.client.form["error"])
        self.press(b"\x17", b"\x7f", b"-", b"w", b"i", b"n")  # ^W, ⌫
        result = self.press(b"\r")
        self.assertEqual((result.action, result.arg),
                         ("rename-window", "my-win"))
        self.assertIsNone(self.client.form)

    def test_session_right_click_rename_and_delete(self):
        self.client._sidebar_chunk()
        row = next(r for r, a in self.client._sidebar_rows
                   if a == ("switch-session", "work"))
        self.press(("\x1b[<2;3;%dM" % (row + 1 + self.client.TOP))
                   .encode())
        self.assertEqual(self.client.menu["title"], "work")
        self.click_menu("이름 바꾸기…")
        self.press(b"\x15", b"m", b"a", b"i", b"n")
        self.assertIsNone(self.press(b"\r"))
        self.assertIn("이미 있는", self.client.form["error"])
        result = self.press(b"2", b"\r")
        self.assertEqual((result.action, result.arg),
                         ("rename-session", ("work", "main2")))
        self.press(("\x1b[<2;3;%dM" % (row + 1 + self.client.TOP))
                   .encode())
        self.click_menu("세션 삭제…")
        result = self.click_menu("삭제 (실행 중인 것 모두 종료)")
        self.assertEqual((result.action, result.arg),
                         ("kill-session", "work"))

    def test_session_menu_shows_where_it_runs(self):
        home = os.path.expanduser("~")
        self.client.sidebar_data_provider = lambda: {"sessions": [
            {"name": "main", "current": True},
            {"name": "reverse-claude", "host": ("mac", "me@10.0.0.5"),
             "provider": "claude", "folder": home + "/proj"},
            {"name": "reverse-codex", "host": None, "provider": "codex",
             "folder": "/tmp/w"},
            {"name": "ssh-box", "host": ("10.0.0.9", "10.0.0.9")}],
            "hosts": [], "keys": []}
        self.client._sidebar_at = 0.0
        self.client._refresh_sidebar()

        def labels(name):
            self.client._session_menu(name, False, 3, 3)
            items = self.client.menu["items"]
            self.assertEqual(items[self.client.menu["sel"]]["label"],
                             "이 세션으로 이동")  # info rows aren't picked
            return [i["label"] for i in items if i.get("info")]
        self.assertEqual(labels("reverse-claude"),
                         ["호스트  mac — me@10.0.0.5", "에이전트  claude",
                          "폴더  ~/proj"])
        self.assertEqual(labels("reverse-codex")[0],
                         "호스트  이 컴퓨터 (로컬 샌드박스)")
        self.assertEqual(labels("ssh-box"), ["호스트  10.0.0.9"])
        self.assertEqual(labels("main"), [])

    def test_sidebar_keys_d_and_e_on_sessions(self):
        self.press(b"\x02", b"h")
        for _ in range(3):  # add-host → + 새 세션 → work
            if self.client._sidebar_pick == ("switch-session", "work"):
                break
            self.press(b"k")
        self.assertEqual(self.client._sidebar_pick,
                         ("switch-session", "work"))
        self.press(b"d")
        self.assertTrue(self.client.menu["confirm"])
        result = self.press(b"y")
        self.assertEqual(result.action, "kill-session")
        self.press(b"e")
        self.assertEqual(self.client.form["kind"], "prompt")

    def test_prefix_s_lists_sessions(self):
        self.press(b"\x02", b"s")
        labels = [i["label"].strip() for i in self.client.menu["items"]]
        self.assertEqual(labels, ["● main", "work"])
        result = self.press(b"j", b"\r")
        self.assertEqual((result.action, result.arg),
                         ("switch-session", "work"))

    def test_bar_buttons_new_window_help_detach(self):
        bar = self.client._bar_chunk()
        self.assertIn(b" + ", bar)
        buttons = dict((b[2], (b, 1)) for b in self.client._bar_buttons
                       if isinstance(b[2], str))  # the bar is the top row
        buttons.update((b[2], (b, 1)) for b in self.client._tab_buttons
                       if isinstance(b[2], str))  # + sits with the tabs
        last = self.client._winsize()[1]  # detach / help: closing rule
        buttons.update((b[2], (b, last)) for b in self.client._foot_buttons)

        def click(name):
            (x0, _x1, _name), row = buttons[name]
            return self.press(("\x1b[<0;%d;%dM" % (x0, row)).encode())
        self.assertEqual(click("new-window").action, "new")
        self.assertIsNone(click("help"))
        self.assertTrue(self.client.help_open)
        self.press(b"\x1b[<0;50;30m")  # the click's release keeps it
        self.assertTrue(self.client.help_open)
        self.press(b"q")
        self.assertEqual(click("detach").action, "detach")

    def test_window_tab_right_click_rename_and_close(self):
        self.client.windows_provider = lambda: [("main", True),
                                                ("logs", False)]
        self.client._bar_chunk()
        tab = next(b for b in self.client._tab_buttons
                   if b[2] == ("window", 1))
        self.press(("\x1b[<2;%d;1M" % tab[0]).encode())
        self.assertEqual(self.client.menu["title"], "1:logs")
        menu_box = self.client._menu_chunk() and self.client.menu["box"]
        self.assertLess(menu_box[2], 30)  # drawn above the bar
        self.click_menu("이름 바꾸기…")
        self.assertEqual(self.client.form["value"], "logs")
        result = self.press(b"2", b"\r")
        self.assertEqual((result.action, result.arg),
                         ("rename-window", (1, "logs2")))
        self.press(("\x1b[<2;%d;1M" % tab[0]).encode())
        result = self.click_menu("이 윈도우로 이동")
        self.assertEqual((result.action, result.arg),
                         ("switch", ("index", 1)))
        self.press(("\x1b[<2;%d;1M" % tab[0]).encode())
        self.click_menu("윈도우 닫기…")
        result = self.click_menu("닫기 (안의 pane 모두 종료)")
        self.assertEqual((result.action, result.arg), ("kill-window", 1))

    def test_swap_panes_by_menu_then_click(self):
        rects = self.client._rects()
        x2, y2, _w2, _h2 = rects["p2"]
        x1, y1, _w1, _h1 = rects["p1"]
        self.press(("\x1b[<2;%d;%dM" % (x2 + 3, y2 + 3)).encode(), rects=rects)
        self.assertIsNone(self.click_menu("자리 바꾸기…", rects))
        self.assertEqual(self.client._swap_from, "p2")
        self.assertIn("클릭", self.client._paste_msg[0])
        self.press(("\x1b[<2;%d;%dm" % (x2 + 3, y2 + 3)).encode(),
                   rects=rects)  # the menu click's release: still waiting
        self.press(("\x1b[<0;%d;%dM" % (x1 + 3, y1 + 3)).encode(),
                   rects=rects)
        self.assertIsNone(self.client._swap_from)
        layout = self.client._window["layout"]
        self.assertEqual((layout["a"]["leaf"], layout["b"]["leaf"]),
                         ("p2", "p1"))
        self.assertEqual(self.client.active_id, "p2")
        self.assertEqual(self.saved_layouts[-1][1]["a"], {"leaf": "p2"})
        self.assertEqual(self.client._rects()["p2"][0], x1)  # now on the left
        self.assertEqual(self.sent, [])  # the pick click isn't forwarded

    def test_move_pane_to_other_window_or_new_one(self):
        self.client.windows_provider = lambda: [("main", True),
                                                ("logs", False)]
        rects = self.client._rects()
        x, y, _w, _h = rects["p2"]
        self.press(("\x1b[<2;%d;%dM" % (x + 3, y + 3)).encode(), rects=rects)
        self.click_menu("다른 윈도우로 옮기기…", rects)
        self.assertEqual([i["label"] for i in self.client.menu["items"]],
                         ["1:logs", "+ 새 윈도우"])
        result = self.click_menu("1:logs", rects)
        self.assertEqual((result.action, result.arg),
                         ("move-pane", ("p2", 1)))
        result = self.press(b"\x02", b"!")
        self.assertEqual((result.action, result.arg),
                         ("move-pane", ("p2", None)))
        self.client.runtimes = self.client.runtimes[:1]
        self.client.active_id = "p1"
        self.assertIsNone(self.press(b"\x02", b"!"))  # one pane: stays
        self.assertIn("하나뿐", self.client._paste_msg[0])

    def test_swap_mode_cancels_on_escape_and_prefix_braces_swap(self):
        self.client._start_swap("p1")
        self.client._input(b"\x1b", {}, flush_esc=True)
        self.assertIsNone(self.client._swap_from)
        self.assertEqual(self.client._window["layout"]["a"], {"leaf": "p1"})
        self.press(b"\x02", b"}")
        layout = self.client._window["layout"]
        self.assertEqual((layout["a"]["leaf"], layout["b"]["leaf"]),
                         ("p2", "p1"))
        self.press(b"\x02", b"{")
        self.assertEqual(self.client._window["layout"]["a"], {"leaf": "p1"})
        self.assertEqual(len(self.saved_layouts), 2)

    def test_pane_copy_goes_to_clipboard(self):
        import base64
        from unittest import mock
        from crowcli import client as client_mod

        class Out(object):
            data = b""

            def write(self, chunk):
                Out.data += chunk

            def flush(self):
                pass
        with mock.patch.dict(os.environ, CROWCLI_CLIPBOARD="osc52"):
            self.client._set_clipboard(Out(), "복사".encode())
        self.assertEqual(Out.data, b"\x1b]52;c;"
                         + base64.b64encode("복사".encode()) + b"\x07")
        self.assertIn("2자", self.client._paste_msg[0])
        calls = []
        with mock.patch.dict(os.environ, CROWCLI_CLIPBOARD="pbcopy"), \
                mock.patch.object(client_mod.subprocess, "run",
                                  lambda args, **kw: calls.append(
                                      (args, kw["input"]))), \
                mock.patch.object(client_mod.threading, "Thread",
                                  lambda target, daemon: mock.Mock(
                                      start=target)):
            Out.data = b""
            self.client._set_clipboard(Out(), b"hi")
        self.assertEqual(calls, [(["pbcopy"], b"hi")])
        self.assertEqual(Out.data, b"")
        with mock.patch.dict(os.environ, CROWCLI_CLIPBOARD="", SSH_TTY="/x"):
            self.assertEqual(self.client._clipboard_mode(), "osc52")

    def test_reverse_panel_resumes_an_earlier_conversation(self):
        import threading as threading_mod
        client = self.client
        calls, gate = [], threading_mod.Event()

        def history(provider, root, host_ref=None, local=False):
            calls.append((provider, root, host_ref["name"], local))
            gate.wait(5)
            return [{"id": "s1", "title": "로그인 버그", "updated":
                     time.time() - 7200}]
        client.history_provider = history
        client.explorer_root_provider = lambda _pane: "/tmp/proj"
        client._toggle_reverse = lambda: setattr(
            client, "reverse_open", not client.reverse_open)
        client._open_reverse_for_host({"name": "mac", "address": "a@b"})
        client.reverse_stage = "provider"
        kinds = [r["kind"] for r in client._reverse_rows()]
        client.reverse_sel = kinds.index("history-open")
        self.assertIsNone(client._reverse_activate())  # claude's row
        self.assertEqual(client.reverse_stage, "history")
        self.assertIn("불러오는 중…",
                      [r["label"] for r in client._reverse_rows()])
        gate.set()
        deadline = time.time() + 5
        while client._history["items"] is None and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(calls, [("claude", "/tmp/proj", "mac", False)])
        rows = client._reverse_rows()
        self.assertEqual(rows[1]["label"], "2시간 전 · 로그인 버그")
        client._reverse_chunk()
        self.assertIn("뒤로", client._reverse_back_label())
        client.reverse_sel = 1
        result = client._reverse_activate()
        self.assertEqual(result.action, "reverse-start")
        self.assertEqual((result.arg["session_id"], result.arg["provider"],
                          result.arg["client_root"]),
                         ("s1", "claude", "/tmp/proj"))

    def test_reverse_history_failure_shows_in_the_panel(self):
        client = self.client

        def history(provider, root, host_ref=None, local=False):
            raise ValueError("서버에 물어보지 못했어요")
        client.history_provider = history
        client._toggle_reverse = lambda: setattr(
            client, "reverse_open", not client.reverse_open)
        client._open_reverse_for_host({"name": "mac", "address": "a@b"})
        client.reverse_stage = "provider"
        client._open_history("codex")
        deadline = time.time() + 5
        while client._history["error"] is None and time.time() < deadline:
            time.sleep(0.01)
        self.assertIn("✗ 서버에 물어보지 못했어요",
                      [r["label"] for r in client._reverse_rows()])
        client._reverse_back()
        self.assertEqual(client.reverse_stage, "provider")

    def test_blank_pane_nudge_resizes_then_restores(self):
        sizes = []

        class Conn(object):
            def __init__(self, name):
                self.name = name

            def send_size(self, cols, rows):
                sizes.append((self.name, cols, rows))
        client = self.client
        rects = client._rects()
        for runtime in client.runtimes:
            runtime.conn = Conn(runtime.id)
            runtime.screen.resize(rects[runtime.id][2], rects[runtime.id][3])
        client.runtimes[1].screen.feed(b"$ prompt")
        client._nudge_at, client._unnudge_at, client._nudged = 10.0, None, []
        client._nudge_tick(rects, 9.0)
        self.assertEqual(sizes, [])
        client._nudge_tick(rects, 10.0)
        w, h = rects["p1"][2], rects["p1"][3]
        self.assertEqual(sizes, [("p1", w, h - 1)])  # only the blank one
        client._nudge_tick(rects, 10.0 + client.NUDGE_HOLD)
        self.assertEqual(sizes, [("p1", w, h - 1), ("p1", w, h)])
        client._nudge_tick(rects, 20.0)
        self.assertEqual(len(sizes), 2)  # once per attach

    def test_drag_divider_resizes_and_saves(self):
        from crowcli.client import split_dividers
        area = self.client._area()
        node, split, strip, origin, span = split_dividers(
            self.client._window["layout"], *area)[0]
        gx, gy = strip[0] + 1, strip[1] + 5
        self.press(("\x1b[<0;%d;%dM" % (gx, gy)).encode(),
                   rects=self.client._rects())
        self.assertIsNotNone(self.client._drag)
        self.press(("\x1b[<32;%d;%dM" % (gx + 10, gy)).encode())
        self.assertGreater(node["ratio"], 0.55)
        self.assertTrue(self.client._focus_dirty)
        self.press(("\x1b[<32;%d;%dM" % (2, gy)).encode())  # clamped
        self.assertGreater(node["ratio"], 0)
        rects = self.client._rects()
        self.assertGreaterEqual(rects["p1"][2], 2)
        self.press(("\x1b[<0;%d;%dm" % (gx + 10, gy)).encode())
        self.assertIsNone(self.client._drag)
        self.assertEqual(self.saved_layouts[-1][0], "w")
        self.assertEqual(self.saved_layouts[-1][1]["ratio"], node["ratio"])
        self.assertEqual(self.sent, [])  # nothing leaked to the panes

    def test_reverse_panel_single_click_and_back(self):
        client = self.client
        client._toggle_reverse = lambda: setattr(
            client, "reverse_open", not client.reverse_open)
        client._open_reverse_for_host({"name": "mac", "address": "a@b"})
        client._reverse_chunk()
        index = [r["kind"] for r in client._reverse_rows()].index(
            "reverse-open")
        x = client._area()[0] + 3
        self.press(("\x1b[<0;%d;%dM" % (x, index + 3 + client.TOP))
                   .encode())
        self.assertEqual(client.reverse_stage, "provider")  # one click
        client._reverse_chunk()
        x0, _x1 = client._reverse_back_hit
        self.press(("\x1b[<0;%d;%dM" % (x0, 1 + client.TOP)).encode())
        self.assertEqual(client.reverse_stage, "menu")
        client._reverse_chunk()
        self.assertIn("닫기", client._reverse_back_label())
        self.press(("\x1b[<0;%d;%dM" % (client._reverse_back_hit[0],
                                          1 + client.TOP)).encode())
        self.assertFalse(client.reverse_open)

    def test_explorer_folder_single_click_and_refresh(self):
        client = self.client
        with tempfile.TemporaryDirectory(prefix="ccw-", dir="/tmp") as ws:
            Path(ws, "sub").mkdir()
            client.explorer_root_provider = lambda _pane: ws
            client._toggle_explorer()
            client._explorer_chunk()
            names = [e[0] for e in client.explorer_entries]
            row = names.index("sub") + 2 + client.TOP  # + panel title
            self.press(("\x1b[<0;4;%dM" % row).encode())
            self.assertEqual(client.explorer_path,
                             os.path.realpath(os.path.join(ws, "sub")))
            Path(ws, "sub", "new.txt").write_text("x")
            client._explorer_chunk()
            self.press(("\x1b[<0;%d;%dM"
                        % (client._explorer_refresh_hit[0], 1 + client.TOP))
                       .encode())
            self.assertIn("new.txt", [e[0] for e in
                                      client.explorer_entries])

    def test_ssh_drop_prompt_options_are_clickable(self):
        rects = self.client._rects()
        x, y, w, h = rects["p2"]
        runtime = self.client._runtime("p2")
        runtime.screen.resize(w, h)
        prompt = "[crow-cli] ssh 연결이 끊겼습니다 — Enter: 다시 접속 · " \
            "q: 연결 끊기 · s: 로컬 셸 "
        runtime.screen.feed(prompt.encode())
        row_text = "".join(c[0] for c in runtime.screen.lines_for_view(0)[0])
        self.assertIn("ssh", row_text)
        lines = runtime.screen.lines_for_view(0)
        hit = None
        for r, line in enumerate(lines[:3]):
            text = "".join(c[0] for c in line)
            if "q: 연결" in text:
                col = 0
                for c in line:
                    if "".join(cc[0] for cc in line[:col + 1]).endswith("q"):
                        break
                    col += 1
                hit = (col, r)
                break
        self.assertIsNotNone(hit)
        gx, gy = x + hit[0] + 1, y + hit[1] + 1
        self.press(("\x1b[<0;%d;%dM" % (gx, gy)).encode(), rects=rects)
        self.assertEqual(self.sent, [b"q\r"])
        self.assertEqual(self.client.active_id, "p2")
        self.press(("\x1b[<0;%d;%dM" % (x + 1, y + h)).encode(), rects=rects)
        self.assertEqual(self.sent, [b"q\r"])  # plain text: nothing sent


def json_copy(value):
    import json
    return json.loads(json.dumps(value))


class PaneSelectTests(unittest.TestCase):
    """Drag / double / triple click selects text in a pane whose app
    doesn't use the mouse, and copies it."""

    def setUp(self):
        from unittest import mock
        from crowcli import imswitch
        from crowcli.client import Client, PaneRuntime
        patcher = mock.patch.multiple(imswitch, to_latin=lambda: None,
                                      restore=lambda _id: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        client = Client(object())
        client._winsize = lambda: (100, 30)
        client._window = {"id": "w", "name": "main", "meta": {},
                          "active_pane": 0, "layout": {"leaf": "p"},
                          "panes": [{"id": "p", "name": "pane0",
                                     "meta": {}}]}
        runtime = PaneRuntime(client._window["panes"][0], client._window)
        client.runtimes, client.active_id = [runtime], "p"
        self.rects = client._rects()
        x, y, w, h = self.rects["p"]
        runtime.screen.resize(w, h)
        self.copied = []
        client._set_clipboard = lambda out, data: self.copied.append(
            data.decode())
        self.client, self.runtime, self.x, self.y = client, runtime, x, y

    def mouse(self, button, col, row, final=b"M"):
        """col/row: 0-based pane cell."""
        self.client._input(("\x1b[<%d;%d;%d" % (
            button, self.x + col + 1, self.y + row + 1)).encode() + final,
            self.rects)

    def test_drag_selects_across_lines_and_copies(self):
        self.runtime.screen.feed(b"first line here\r\nsecond line\r\n")
        self.mouse(0, 6, 0)
        self.mouse(32, 9, 1)
        spans = self.client._selected_spans(self.runtime)
        self.assertEqual(spans[0][0], 6)
        self.assertEqual(spans[1], (0, 9))
        self.mouse(0, 9, 1, b"m")
        self.assertEqual(self.copied, ["line here\nsecond lin"])
        self.assertIsNotNone(self.client._select)  # stays highlighted
        self.client._input(b"x", self.rects)
        self.assertIsNone(self.client._select)  # typing clears it

    def test_double_click_word_and_triple_click_line(self):
        self.runtime.screen.feed(b"open ~/dev/a.txt (now)\r\n")
        for _ in range(2):
            self.mouse(0, 8, 0)
            self.mouse(0, 8, 0, b"m")
        self.assertEqual(self.copied, ["~/dev/a.txt"])
        self.mouse(0, 8, 0)
        self.mouse(0, 8, 0, b"m")
        self.assertEqual(self.copied[-1], "open ~/dev/a.txt (now)")

    def test_plain_click_selects_nothing(self):
        self.runtime.screen.feed(b"hello\r\n")
        self.mouse(0, 1, 0)
        self.mouse(0, 1, 0, b"m")
        self.assertEqual(self.copied, [])
        self.assertIsNone(self.client._select)

    def test_apps_using_the_mouse_get_the_drag_instead(self):
        sent = []

        class Conn(object):
            def send(self, kind, data):
                sent.append(data)
        self.runtime.conn = Conn()
        self.runtime.screen.feed(b"\x1b[?1000h\x1b[?1006hTUI")
        self.mouse(0, 1, 0)
        self.mouse(32, 3, 0)
        self.mouse(0, 3, 0, b"m")
        self.assertIsNone(self.client._select)
        self.assertEqual(len(sent), 3)
        self.assertEqual(self.copied, [])

    def test_drag_past_the_top_scrolls_into_history(self):
        for i in range(60):
            self.runtime.screen.feed(("row %02d\r\n" % i).encode())
        self.mouse(0, 0, 1)
        for _ in range(5):
            self.mouse(32, 0, 0)  # held on the top row
        self.assertEqual(self.runtime.view_offset, 5)
        self.mouse(0, 0, 0, b"m")
        lines = self.copied[0].splitlines()
        self.assertEqual(len(lines), 7)  # row 1 up through 5 scrolled rows
        numbers = [int(l.split()[1]) for l in lines[:-1]]
        self.assertEqual(numbers, list(range(numbers[0], numbers[0] + 6)))
        self.assertEqual(lines[-1], "r")  # up to the anchor cell (col 0)

    def test_selection_is_drawn_reversed(self):
        self.runtime.screen.feed(b"abcdef")
        self.mouse(0, 1, 0)
        self.mouse(32, 3, 0)

        class Out(object):
            data = b""

            def write(self, chunk):
                Out.data += chunk

            def flush(self):
                pass
        self.client._render(Out(), self.rects, force=True)
        self.assertIn(b"a\x1b[0;7mbcd\x1b[0mef", Out.data)


class ImagePasteTests(unittest.TestCase):
    def test_ctrl_v_uploads_clipboard_image_for_remote_panes(self):
        from unittest import mock
        from crowcli import clipimage
        from crowcli.client import Client, PaneRuntime
        sent = []

        class Conn(object):
            def send(self, kind, data):
                sent.append(data)
        uploads = []

        def target(pane_meta, window_meta):
            if not window_meta.get("remote_host"):
                return None
            return lambda data: uploads.append(data) or \
                "/tmp/crow-clipboard-x/image.png"
        client = Client(object(), image_target=target)
        client._winsize = lambda: (80, 24)
        local = PaneRuntime({"id": "p", "name": "pane0"}, {"meta": {}})
        local.conn = Conn()
        client.runtimes, client.active_id = [local], "p"
        client._input(b"\x16", {})
        self.assertEqual(sent, [b"\x16"])  # local: Ctrl-V passes through
        del sent[:]
        remote = PaneRuntime({"id": "p", "name": "pane0"},
                             {"meta": {"remote_host": "u@h"}})
        remote.conn = Conn()
        client.runtimes = [remote]
        with mock.patch.object(clipimage, "read_png",
                               return_value=clipimage.PNG_MAGIC + b"x"):
            client._input(b"\x16", {})
            for _ in range(100):
                if client._paste_queue:
                    break
                time.sleep(0.01)
        client._flush_pastes()
        self.assertEqual(uploads, [clipimage.PNG_MAGIC + b"x"])
        self.assertEqual(sent, [b"/tmp/crow-clipboard-x/image.png "])
        self.assertIn("이미지 첨부", client._bar_text(80)[0])
        with mock.patch.object(clipimage, "read_png", return_value=None):
            client._input(b"\x16", {})
            for _ in range(100):
                if client._paste_queue:
                    break
                time.sleep(0.01)
        client._flush_pastes()
        self.assertEqual(sent[-1], b"\x16")  # no image: ordinary Ctrl-V

    def test_pasted_path_quotes_unsafe_paths(self):
        from crowcli import clipimage
        self.assertEqual(clipimage.pasted_path("/tmp/a.png"), "/tmp/a.png ")
        self.assertEqual(clipimage.pasted_path("/tmp/it's x.png"),
                         "'/tmp/it'\\''s x.png' ")
        with self.assertRaises(ValueError):
            clipimage.validate(b"GIF89a")


class WindowTabTests(unittest.TestCase):
    def test_bar_shows_clickable_window_tabs(self):
        from crowcli.client import Client
        client = Client(object(), status_provider=lambda: " demo | shell ",
                        windows_provider=lambda: [("main", False),
                                                  ("logs", True),
                                                  ("build", False)])
        client._winsize = lambda: (100, 24)
        bar = client._bar_chunk()
        self.assertIn(theme.besc(theme.SELECTED) + b" 1 logs ", bar)  # current
        self.assertIn(b" 0 main ", bar)
        self.assertTrue(bar.startswith(b"\x1b[1;1H"))  # tabs: first row
        tabs = [b for b in client._tab_buttons if b[2] != "new-window"]
        self.assertEqual([b[2] for b in tabs],
                         [("window", 0), ("window", 1), ("window", 2)])
        # Hosts │ Files on the left; the tabs start over the panes, their
        # │ on the panel's edge. Session and hints sit in the closing rule.
        self.assertEqual(tabs[0][0], client._area()[0] + 1)
        self.assertIn(theme.besc(theme.LINE) + "─".encode() * 10, bar)
        self.assertIn(b"\x1b[24;1H", bar)  # the closing rule
        self.assertIn(client.SESSION_STYLE + b" demo | shell ", bar)
        self.assertIn(b"C-b ? help " + theme.besc(theme.LINE), bar)
        x = tabs[2][0] + 1
        click = ("\x1b[<0;%d;1M\x1b[<0;%d;1m" % (x, x)).encode()
        result = client._input(click, {})
        self.assertEqual((result.action, result.arg), ("switch", ("index", 2)))

    def test_explorer_docks_beside_panes_and_shares_focus(self):
        from crowcli.client import Client, PaneRuntime
        sent = []

        class Conn(object):
            def send(self, kind, data):
                sent.append(data)
        client = Client(object())
        client._winsize = lambda: (120, 24)
        runtime = PaneRuntime({"id": "p", "name": "pane0", "cwd": "/tmp"},
                              {"meta": {}})
        runtime.conn = Conn()
        client.runtimes, client.active_id = [runtime], "p"
        client._toggle_explorer()
        width = client._sidebar_span()[0]
        self.assertEqual(client._area()[0], width + 1)  # panes after it + gap
        self.assertTrue(client.explorer_focus)
        client._input(b"j", {})
        self.assertEqual(sent, [])  # explorer has the keys
        rects = {"p": (width + 1, 0, 119 - width, 23)}
        client._input(("\x1b[<0;%d;5M" % (width + 10)).encode(), rects)
        self.assertTrue(client.explorer_open)  # still visible
        self.assertFalse(client.explorer_focus)
        client._input(b"j", rects)
        self.assertEqual(sent, [b"j"])  # terminal gets the keys
        client._input(b"\x1b[<0;5;5M", rects)  # click the explorer
        self.assertTrue(client.explorer_focus)

    def test_hosts_button_toggles_the_sidebar(self):
        from crowcli.client import Client
        client = Client(object())
        client._winsize = lambda: (100, 24)
        client._sidebar_data = {"sessions": [], "hosts": []}
        client._refresh_sidebar = lambda: None
        try:
            self.assertEqual(client._area()[0], 28)  # sidebar shown
            client._bar_chunk()
            hosts = [b for b in client._bar_buttons if b[2] == "sidebar"][0]
            click = ("\x1b[<0;%d;1M" % hosts[0]).encode()  # top bar
            client._input(click, {})
            self.assertFalse(Client.sidebar_open)
            self.assertEqual(client._area()[0], 0)  # panes take the width
            self.assertEqual(client._sidebar_chunk(), b"")
            self.assertIn(theme.besc(theme.TEXT) + b" Hosts ",
                          client._bar_chunk())  # closed: plain, like a tab
            client._input(click, {})
            self.assertTrue(Client.sidebar_open)
            self.assertIn(theme.besc(theme.SELECTED) + b" Hosts ",
                          client._bar_chunk())  # open: the chip
            client.explorer_open = True  # Hosts takes the left side back
            client._input(click, {})
            self.assertFalse(client.explorer_open)
            self.assertTrue(Client.sidebar_open)
        finally:
            Client.sidebar_open = True


class PanelWidthTests(unittest.TestCase):
    """Korean labels are 2 cells wide: panel rows must not protrude."""

    @staticmethod
    def _display_width(chunk):
        import re as _re
        from crowcli.vt import char_width
        text = _re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", chunk.decode())
        return sum(char_width(c) for c in text)

    def test_reverse_panel_rows_are_exact_width(self):
        from crowcli.client import Client
        client = Client(object())
        client.reverse_open = True
        client._pending_local = True
        client.reverse_data = {"hosts": []}
        area_w = client._area()[2]
        width = min(40, area_w)
        chunk = client._reverse_chunk()
        # title + subtitle + its rows + bottom, each exactly `width`; the
        # panel is only as tall as what it lists
        height = len(client._reverse_rows()) + 3
        self.assertLess(height, client._area()[3])
        self.assertEqual(self._display_width(chunk), width * height)

    def test_explorer_panel_rows_are_exact_width(self):
        from crowcli.client import Client
        client = Client(object())
        client.explorer_open = True
        client.explorer_path = "/tmp/한글폴더"
        client.explorer_entries = [("긴한글이름파일.txt", False,
                                    "/tmp/한글폴더/긴한글이름파일.txt"),
                                   ("폴더", True, "/tmp/한글폴더/폴더")]
        width = client._sidebar_span()[0]  # docked in the left column
        area_h = client._area()[3]
        chunk = client._explorer_chunk()
        self.assertEqual(self._display_width(chunk), (width + 1) * area_h)
        client.explorer_path = "/tmp/" + "아주긴폴더이름" * 6
        chunk = client._explorer_chunk()
        self.assertEqual(self._display_width(chunk), (width + 1) * area_h)
        self.assertIn(" …".encode(), chunk)  # the path keeps its tail
        self.assertIn("↻".encode(), chunk)  # and the refresh button

    def test_explorer_and_sidebar_never_show_together(self):
        from crowcli.client import Client
        client = Client(object(), sidebar_data_provider=lambda: {
            "sessions": [], "hosts": [{"name": "mac", "address": "u@h"}]})
        self.assertNotEqual(client._sidebar_chunk(), b"")
        self.assertEqual(client._area()[0], 28)
        client.explorer_open = True
        self.assertEqual(client._sidebar_chunk(), b"")
        # the explorer takes the sidebar's column; panes sit beside it
        self.assertEqual(client._area()[0], client._sidebar_span()[0] + 1)
        client.explorer_open = False
        self.assertEqual(client._area()[0], 28)

    def test_pad_measures_display_width(self):
        from crowcli.client import Client
        client = Client(object())
        self.assertEqual(client._width(client._pad(" 리버스 에이전트", 38, "─")), 38)
        self.assertEqual(client._width(client._pad("대상: 로컬 샌드박스", 38)), 38)


class KoreanPrefixTests(unittest.TestCase):
    """두벌식 IME: prefix commands must work without switching to English."""

    def test_jamo_maps_to_prefix_keys(self):
        from crowcli.client import Client, latin_key
        self.assertEqual(latin_key("ㅇ"), "d")
        self.assertEqual(latin_key("ㄷ"), "e")
        self.assertEqual(latin_key("d"), "d")
        client = Client(object())
        client._prefix_pending = True
        result = client._input("ㅇ".encode(), {})
        self.assertEqual(result.action, "detach")
        client._prefix_pending = True
        result = client._input("ㅊ".encode(), {})
        self.assertEqual(result.action, "new")

    def test_prefix_arrow_repeats_like_tmux(self):
        from crowcli.client import Client
        moves, sent = [], []

        class Conn(object):
            def send(self, kind, data=b""):
                sent.append(data)

        class Active(object):
            conn = Conn()
            pane = {}
            meta = {}
        client = Client(object())
        client._focus_direction = lambda d, r: moves.append(d) or True
        client._active = lambda: Active()
        client._start_image_paste = lambda active: False
        client._input(b"\x02\x1b[C", {})
        client._input(b"\x1b[C", {})  # within repeat-time: no prefix
        client._input(b"\x1b[B", {})
        self.assertEqual(moves, ["right", "right", "down"])
        self.assertEqual(sent, [])
        client._input(b"x", {})  # any other key ends repeat mode
        client._input(b"\x1b[C", {})
        self.assertEqual(moves, ["right", "right", "down"])
        client._repeat_until = 0.0
        client._input(b"\x02\x1b[A", {})
        client._repeat_until = 1.0  # expired
        client._input(b"\x1b[A", {})
        self.assertEqual(moves[-1:], ["up"])
        self.assertEqual(len(moves), 4)

    def test_jamo_in_panels(self):
        from crowcli.client import Client
        client = Client(object())
        client._prefix_pending = True
        client._input("ㄷ".encode(), {})  # physical E opens the explorer
        self.assertTrue(client.explorer_open)
        client._explorer_key("ㅂ".encode())  # physical Q closes it
        self.assertFalse(client.explorer_open)

    def test_prefix_switches_ime_to_latin_and_back(self):
        from unittest import mock
        from crowcli import client as client_mod
        calls = []
        def to_latin():
            calls.append("latin")
            return "KO"
        with mock.patch.object(client_mod.imswitch, "to_latin",
                               to_latin), \
                mock.patch.object(client_mod.imswitch, "restore",
                                  lambda sid: calls.append(sid)):
            client = client_mod.Client(object())
            client._input(b"\x02", {})
            self.assertEqual(calls, ["latin"])
            client._input(b"z", {})  # command done: back to Korean
            self.assertEqual(calls, ["latin", "KO"])
            client._input(b"\x02", {})
            client._input(b"e", {})  # explorer stays in ABC while open
            self.assertEqual(calls, ["latin", "KO", "latin"])
            client._explorer_key(b"q")
            client._input(b"\x1b[A", {})
            self.assertEqual(calls[-1], "KO")


    def test_switching_is_off_by_default(self):
        import os
        from unittest import mock
        from crowcli import imswitch
        picked = []
        env = dict(os.environ)
        env.pop("CROWCLI_IME_SWITCH", None)
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(imswitch, "current",
                                  lambda: "com.apple.inputmethod.Korean"), \
                mock.patch.object(imswitch, "select",
                                  lambda sid: picked.append(sid) or True):
            self.assertIsNone(imswitch.to_latin())  # it crashes Terminal.app
            self.assertEqual(picked, [])

    def test_prefix_then_ctrl_letter_is_the_letter(self):
        # A Korean IME holds "d" (as ㅇ) until the next key, but sends
        # Ctrl-D at once: C-b C-d must detach like C-b d.
        from crowcli.client import Client
        client = Client(object())
        self.assertIsNone(client._input(b"\x02", {}))
        result = client._input(b"\x04", {})
        self.assertEqual(result.action, "detach")
        client._input(b"\x02", {})
        client._input(b"\x05", {})  # C-b C-e: the file explorer
        self.assertTrue(client.explorer_open)


class ThemeTests(unittest.TestCase):
    def test_colours_live_only_in_the_theme(self):
        # One palette: a 256-colour code anywhere else would drift from it.
        import re
        root = Path(__file__).resolve().parents[1] / "crowcli"
        for path in root.glob("*.py"):
            if path.name in ("theme.py", "vt.py"):  # vt parses app colours
                continue
            found = re.findall(r"[34]8;5;\d+", path.read_text())
            self.assertEqual(found, [], path.name)
