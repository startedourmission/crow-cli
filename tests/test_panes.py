"""Pane splits: layout maths, VT screen, and live attach compositing —
two shells visible at once, input routed to the focused pane."""
import os
from pathlib import Path
import pty
import select
import struct
import subprocess
import tempfile
import termios
import time
import unittest

REPO = Path(__file__).resolve().parents[1]
CROW = str(REPO / "crow")
import sys
sys.path.insert(0, str(REPO))
from crowcli.client import compute_rects  # noqa: E402
from crowcli.vt import Screen  # noqa: E402


class LayoutTests(unittest.TestCase):
    def test_vertical_and_horizontal_splits(self):
        panes = {"a": {}, "b": {}, "c": {}}
        tree = {"split": "v", "ratio": 0.5,
                "a": {"leaf": "a"},
                "b": {"split": "h", "ratio": 0.5,
                      "a": {"leaf": "b"}, "b": {"leaf": "c"}}}
        rects = compute_rects(tree, panes, 0, 0, 80, 23)
        self.assertEqual(rects["a"][1:], (0, 39, 23))
        self.assertEqual(rects["b"][0], 41)  # after 2-col divider
        self.assertEqual(rects["c"][1], rects["b"][1] + rects["b"][3] + 2)
        widths = rects["a"][2] + 2 + rects["b"][2]
        self.assertEqual(widths, 80)


class MovePaneTests(unittest.TestCase):
    def make(self):
        from crowcli import registry
        reg = registry.Registry()
        session = reg.create_session("s")
        w0 = reg.add_window(session, cwd="/tmp",
                            meta={"session_root": "/sock"})
        first = registry.active_pane(w0)
        first["meta"] = {}  # an old-style pane reading its window's meta
        second = reg.add_pane(w0, cwd="/tmp", direction="v",
                              target_id=first["id"])
        w1 = reg.add_window(session, cwd="/tmp")
        return registry, reg, session, w0, w1, first, second

    def test_move_into_other_window_splits_beside_active(self):
        registry, reg, session, w0, w1, first, second = self.make()
        moved = reg.move_pane(session, first["id"], w1)
        self.assertIs(moved, w1)
        self.assertEqual(session["active"], 1)
        ids = registry.layout_pane_ids(w1["layout"])
        self.assertEqual(ids[-1], first["id"])
        self.assertEqual(len(ids), 2)
        self.assertEqual(registry.active_pane(w1)["id"], first["id"])
        self.assertEqual(first["meta"]["session_root"], "/sock")
        self.assertEqual(registry.layout_pane_ids(w0["layout"]),
                         [second["id"]])

    def test_last_pane_moving_out_removes_its_window(self):
        registry, reg, session, w0, w1, first, second = self.make()
        reg.move_pane(session, first["id"], w1)
        reg.move_pane(session, second["id"], w1)
        self.assertEqual(session["windows"], [w1])
        self.assertEqual(session["active"], 0)
        self.assertEqual(len(w1["panes"]), 3)

    def test_break_into_new_window(self):
        registry, reg, session, w0, w1, first, second = self.make()
        moved = reg.move_pane(session, second["id"])
        self.assertEqual(moved["layout"], {"leaf": second["id"]})
        self.assertEqual(session["windows"][-1], moved)
        self.assertEqual(session["active"], 2)
        self.assertNotIn(moved["name"], (w0["name"], w1["name"]))
        self.assertEqual(moved["meta"].get("session_root"), "/sock")


class VtTests(unittest.TestCase):
    def test_osc52_copy_is_collected_and_queries_ignored(self):
        import base64
        screen = Screen(40, 5)
        text = ("한글 copy " * 300).encode()  # far past the 256-char OSC cap
        screen.feed(b"a\x1b]52;c;" + base64.b64encode(text) + b"\x07b"
                    + b"\x1b]52;c;?\x1b\\" + b"\x1b]52;c;!!bad\x07c")
        self.assertEqual(screen.clipboard, [text])
        self.assertEqual("".join(c[0] for c in screen.grid[0]).rstrip(),
                         "abc")
        screen.feed(b"\x1b]52;c;" + base64.b64encode(b"x"))  # split write
        screen.feed(b"\x1b\\")
        self.assertEqual(screen.clipboard[-1], b"x")

    def text(self, screen, row=0):
        return "".join(cell[0] for cell in screen.grid[row]).rstrip()

    def test_print_cursor_and_erase(self):
        screen = Screen(10, 3)
        screen.feed(b"hello\x1b[1;3HX\x1b[K")
        self.assertEqual(self.text(screen), "heX")
        screen.feed(b"\x1b[2;1Hworld")
        self.assertEqual(self.text(screen, 1), "world")

    def test_alt_screen_restores_main(self):
        screen = Screen(10, 2)
        screen.feed(b"main\x1b[?1049halt\x1b[?1049l")
        self.assertEqual(self.text(screen), "main")

    def test_scroll_keeps_scrollback(self):
        screen = Screen(5, 2)
        screen.feed(b"one\r\ntwo\r\nthree")
        self.assertEqual(self.text(screen, 1), "three")
        self.assertTrue(any("one" in "".join(c[0] for c in line)
                            for line in screen.scrollback))

    def test_prompt_sp_mark_filtered_on_width_mismatch(self):
        # zsh prompt_sp: '%' + fill-to-EOL spaces + CR space CR. Recorded
        # at a wider width than the screen, the fill wraps and used to
        # leave a stray '%' line after every prompt.
        screen = Screen(10, 6)
        screen.feed(b"hello\r\n")
        screen.feed(b"\x1b[1m\x1b[7m%\x1b[27m\x1b[1m\x1b[0m"
                    + b" " * 19 + b"\r \r")
        screen.feed(b"PROMPT$ ls\r\nok\r\n")
        texts = ["".join(c[0] for c in line).rstrip()
                 for line in screen.lines_for_view(0)]
        texts += ["".join(c[0] for c in line).rstrip()
                  for line in screen.scrollback]
        self.assertNotIn("%", texts)
        self.assertIn("PROMPT$ ls", texts)

    def test_plain_percent_line_survives(self):
        screen = Screen(10, 6)
        screen.feed(b"%\r\ndone\r\n")
        texts = ["".join(c[0] for c in line).rstrip()
                 for line in screen.lines_for_view(0)]
        self.assertIn("%", texts)

    def test_sgr_and_wide_chars(self):
        screen = Screen(10, 1)
        screen.feed("\x1b[31mab\x1b[0m가나".encode())
        self.assertEqual(screen.grid[0][0][1][0], ("p", 1))
        self.assertEqual(screen.grid[0][2][0], "가")
        self.assertEqual(screen.grid[0][3][0], "")  # wide continuation

    def test_replay_skips_to_last_clear_only_in_alt_screen(self):
        def text(screen):
            return ["".join(c[0] for c in row).rstrip()
                    for row in screen.grid]
        junk = b"\x1b[31mjunk \xed\x95\x9c\xea\xb8\x80\r\n" * 40000
        alt = (b"\x1b[?1049h\x1b[?1h\x1b[?1002h" + junk
               + b"\x1b[2J\x1b[Hhello \xed\x95\x9c\xea\xb8\x80")
        fast, full = Screen(20, 5), Screen(20, 5)
        fast.feed_replay(alt)
        full.feed(alt)
        self.assertEqual(text(fast), text(full))
        self.assertEqual(text(fast)[0], "hello 한글")
        self.assertTrue(fast.alt and fast.app_cursor)
        self.assertEqual(fast.mouse_mode, full.mouse_mode)
        shell = junk + b"\x1b[2J\x1b[Hprompt"  # main screen: no skip
        fast, full = Screen(20, 5), Screen(20, 5)
        fast.feed_replay(shell)
        full.feed(shell)
        self.assertEqual(len(fast.scrollback), len(full.scrollback))

    def test_fast_path_matches_wrapping_and_wide_text(self):
        screen = Screen(5, 3)
        screen.feed("abcdefg\x1b[2;1H가나다\x1b[1;3Hz".encode())
        rows = ["".join(c[0] for c in row) for row in screen.grid]
        self.assertEqual(rows[0], "abzde")
        self.assertEqual(rows[1], "가나다")  # "fg" wrapped, overwritten
        self.assertEqual((screen.cx, screen.cy), (3, 0))

    def test_colour_queries_get_the_outer_terminals_colours(self):
        screen = Screen(10, 2)
        screen.feed(b"\x1b]11;?\x07")
        self.assertEqual(screen.responses, [])  # unknown: stay silent
        Screen.term_colors = {"10": "rgb:0000/0000/0000",
                              "11": "rgb:ffff/ffff/ffff"}
        try:
            screen.feed(b"\x1b]11;?\x07ab\x1b]10;?\x1b\\\x1b]0;title\x07")
        finally:
            Screen.term_colors = {}
        self.assertEqual(screen.responses, [
            b"\x1b]11;rgb:ffff/ffff/ffff\x07",
            b"\x1b]10;rgb:0000/0000/0000\x1b\\"])
        self.assertEqual("".join(c[0] for c in screen.grid[0][:2]), "ab")

    def test_keyboard_mode_sequences_are_not_styles(self):
        screen = Screen(10, 1)
        screen.feed(b"ab\x1b[s\x1b[>4;2m\x1b[>4m\x1b[>1u\x1b[<u\x1b[>0qcd")
        self.assertEqual("".join(c[0] for c in screen.grid[0][:4]), "abcd")
        self.assertFalse(any(c[1][5] for c in screen.grid[0]))  # underline
        # only the XTVERSION query (>0q) is answered; key modes are not
        self.assertEqual(screen.responses, [b"\x1bP>|crow-cli\x1b\\"])


class PaneAttachTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory(prefix="cch-", dir="/tmp")
        self.root = tempfile.TemporaryDirectory(prefix="ccr-", dir="/tmp")
        self.env = dict(os.environ, CROWCLI_HOME=self.home.name,
                        CROWCLI_SESSION_ROOT=self.root.name,
                        SHELL="/bin/sh", TERM="xterm-256color")

    def tearDown(self):
        subprocess.run([CROW, "kill-session", "-t", "demo"], env=self.env,
                       capture_output=True, timeout=30)
        self.home.cleanup()
        self.root.cleanup()

    def cli(self, *args):
        result = subprocess.run([CROW] + list(args), env=self.env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0,
                         "%s: %s" % (args, result.stderr))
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

    def test_split_by_prefix_and_focus_routing(self):
        self.cli("new", "-d", "-s", "demo", "--", "exec /bin/sh")
        out = self.attach([
            (b"echo MARKER_LEFT_$((40+2))\n", 1.0),
            (b"\x02%", 2.0),                      # split left/right
            (b"echo MARKER_RIGHT_$((10+5))\n", 1.0),
            (b"\x02\x1b[D", 1.5),                 # focus left (prefix+arrow)
            (b"echo BACK_LEFT_$((1+1))\n", 1.0),
            (b"\x02d", 1.0),
        ])
        self.assertIn(b"MARKER_LEFT_42", out)
        self.assertIn(b"MARKER_RIGHT_15", out)
        self.assertIn(b"BACK_LEFT_2", out)
        self.assertIn("│".encode(), out)          # pane divider drawn
        listing = self.cli("ls").stdout
        self.assertIn("2 pane(s)", listing)

    def test_both_panes_render_together_on_attach(self):
        self.cli("new", "-d", "-s", "demo", "--", "exec /bin/sh")
        self.cli("split-window", "-t", "demo")
        out = self.attach([
            (b"echo ONLY_IN_ACTIVE_$((7*7))\n", 1.0),
            (b"\x02d", 1.0),
        ])
        # The inactive pane's shell prompt and the active pane's marker
        # are composited in the same attach rendering.
        self.assertIn(b"ONLY_IN_ACTIVE_49", out)
        self.assertIn("│".encode(), out)
        # Pane sizes: 80 cols split with a 1-col divider, 23 rows high.
        out2 = self.attach([
            (b"printf '__SZ__'; stty size\n", 1.0),
            (b"\x02d", 1.0),
        ])
        self.assertIn(b"__SZ__21 ", out2)  # 24 - bar - rule - closing rule
        self.assertNotIn(b"__SZ__21 80", out2)

    def test_app_waiting_for_startup_replies_gets_them_on_attach(self):
        # Like agy: ask DA1/DA2/XTVERSION, draw nothing until DA2 comes
        # back. Nothing is attached when it starts (a reverse agent is
        # launched on the server first), so attaching must answer.
        script = Path(self.home.name, "waiter.py")
        script.write_text(
            "import os, sys, tty\n"
            "tty.setraw(0)\n"
            "os.write(1, b'\\x1b[>q\\x1b[c\\x1b[>c')\n"
            "got = b''\n"
            "while b'>1;' not in got:\n"
            "    got += os.read(0, 64)\n"
            "os.write(1, b'\\r\\nREADY_' + str(6 * 7).encode())\n"
            "os.read(0, 1)\n")
        self.cli("new", "-d", "-s", "demo", "--",
                 "%s %s" % (sys.executable, script))
        time.sleep(1.0)
        self.assertNotIn("READY_42", self.cli("capture", "-t", "demo").stdout)
        self.attach([(b"", 1.5), (b"\x02d", 1.0)])
        self.assertIn("READY_42", self.cli("capture", "-t", "demo").stdout)

    def test_broken_last_session_opens_a_working_one(self):
        import json
        self.cli("new", "-d", "-s", "demo", "--", "exec /bin/sh")
        state_path = Path(self.home.name, "state.json")
        state = json.loads(state_path.read_text())
        broken = dict(state["sessions"][0], name="broken", windows=[],
                      last_attached=time.time() + 100)
        state["sessions"].append(broken)
        state_path.write_text(json.dumps(state))
        master, slave = pty.openpty()
        import fcntl
        fcntl.ioctl(slave, termios.TIOCSWINSZ,
                    struct.pack("HHHH", 24, 80, 0, 0))
        proc = subprocess.Popen([CROW, "a"], stdin=slave, stdout=slave,
                                stderr=slave, env=self.env)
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
        drain(2)
        # The failure is said once on the plain terminal; Enter goes on.
        self.assertIn("broken 열기 실패".encode(), out)
        os.write(master, b"\r")
        drain(2)
        self.assertIn("sh-".encode(), out)  # demo's shell is on screen
        os.write(master, b"\x02d")
        end = time.time() + 10
        while time.time() < end and proc.poll() is None:
            if select.select([master], [], [], 0.05)[0]:
                try:
                    out += os.read(master, 65536)
                except OSError:
                    break
        proc.wait(timeout=10)
        os.close(master)
        self.assertEqual(proc.returncode, 0, out[-300:])
        self.assertIn("broken", self.cli("ls").stdout)  # left for later

    def test_cut_replay_asks_the_app_to_redraw(self):
        # More output than the daemon keeps: the replay starts mid-stream,
        # so the app is resized once to make it repaint (claude redraws
        # only changed lines otherwise).
        script = Path(self.home.name, "chatty.py")
        script.write_text(
            "import fcntl, signal, struct, sys, termios, time\n"
            "def size():\n"
            "    return fcntl.ioctl(0, termios.TIOCGWINSZ, b'\\0' * 8)\n"
            "last = [size()]\n"
            "def redraw(*_):\n"
            "    # like Node TUIs: a same-size SIGWINCH is ignored\n"
            "    if size() == last[0]: return\n"
            "    last[0] = size()\n"
            "    sys.stdout.write('\\r\\nREDRAWN_%d' % (6 * 7)); sys.stdout.flush()\n"
            "signal.signal(signal.SIGWINCH, redraw)\n"
            "line = 'x' * 99 + '\\n'\n"
            "for _ in range(46000): sys.stdout.write(line)\n"
            "sys.stdout.write('FILLED\\n'); sys.stdout.flush()\n"
            "while True: time.sleep(1)\n")
        self.cli("new", "-d", "-s", "demo", "--",
                 "%s %s" % (sys.executable, script))
        deadline = time.time() + 20
        while time.time() < deadline and "FILLED" not in \
                self.cli("capture", "-t", "demo").stdout[-200:]:
            time.sleep(0.3)
        # The first attach changes the pane's size (a redraw anyway); the
        # second one, at the same size, only redraws because of the cut.
        self.attach([(b"", 2.0), (b"\x02d", 1.0)])
        before = self.cli("capture", "-t", "demo").stdout.count("REDRAWN_42")
        self.attach([(b"", 2.0), (b"\x02d", 1.0)])
        after = self.cli("capture", "-t", "demo").stdout.count("REDRAWN_42")
        self.assertGreater(after, before)

    def test_drawn_screen_does_not_get_old_replies_again(self):
        script = Path(self.home.name, "drawn.py")
        script.write_text(
            "import os, tty\n"
            "tty.setraw(0)\n"
            "os.write(1, b'\\x1b[c' + b'DRAWN')\n"
            "got = b''\n"
            "while True:\n"
            "    got += os.read(0, 64)\n"
            "    os.write(1, b'\\r\\nGOT_%d' % got.count(b'62;'))\n")
        self.cli("new", "-d", "-s", "demo", "--",
                 "%s %s" % (sys.executable, script))
        time.sleep(1.0)
        self.attach([(b"", 1.0), (b"\x02d", 1.0)])
        self.assertNotIn("GOT_", self.cli("capture", "-t", "demo").stdout)


if __name__ == "__main__":
    unittest.main()
