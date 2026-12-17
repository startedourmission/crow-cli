"""Attach renderer: composites every pane of a window onto the real
terminal (tmux/herdr style), with a status bar on the last row.

Each pane is a crow-session daemon; its output feeds a per-pane VT
screen (`crowcli/vt.py`) and this client paints the grids according to
the window's split layout. The child PTYs never see the real terminal
size — they get their pane rectangle — so full-screen agent TUIs stay
inside their pane and the borders/status bar are never overwritten.
"""
import base64
import os
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
import tty

from . import clipimage, daemon as daemon_mod, imswitch, outtrace, \
    registry as registry_mod
from . import theme
from .vt import DEFAULT_ATTR, Screen, char_width, sgr_for

PREFIX = b"\x02"  # Ctrl-B, like tmux
RULE = object()  # a sidebar row drawn as a line
GAP = object()  # a blank sidebar row that goes first when space runs out

HELP_KEYS = [
    ("d", "detach (세션 유지)"),
    ("%", "좌우로 분할"),
    ('"', "위아래로 분할"),
    ("←↑↓→ o", "pane 이동 (방향키는 0.5초 안에 연타 가능)"),
    ("z", "pane 확대 / 복원"),
    ("{  }", "pane 자리 바꾸기 (앞 / 뒤 pane과)"),
    ("Space", "분할 방향 바꾸기 (좌우 ↔ 위아래)"),
    ("!", "pane을 새 윈도우로 떼어내기"),
    ("x", "pane 닫기"),
    ("m", "pane 메뉴 (우클릭 메뉴와 같음)"),
    ("c", "새 윈도우"),
    ("n  p", "다음 / 이전 윈도우"),
    ("0-9", "윈도우 선택"),
    ("s", "세션 선택 (목록 팝업)"),
    (",  $", "윈도우 / 세션 이름"),
    ("e", "파일 탐색기"),
    ("a", "호스트 · 리버스"),
    ("f", "리버스 pane 작업 폴더 바꾸기 (새 대화)"),
    ("h", "사이드바 키보드 조작 (호스트·세션·키)"),
    ("C-b", "Ctrl-B 그대로 보내기"),
]

MOUSE_RE = re.compile(rb"^\x1b\[<(\d+);(\d+);(\d+)([Mm])$")
ARROW_RE = re.compile(rb"^\x1b[\[O][ABCD]$")
OSC_COLOUR_RE = re.compile(rb"\x1b\](1[01]);(rgb:[0-9a-fA-F/]+)(?:\x07|\x1b\\)")

KOREAN_TO_KEY = dict(pair.split(":") for pair in (
    "ㄱ:r ㄲ:r ㄴ:s ㄷ:e ㄸ:e ㄹ:f ㅁ:a ㅂ:q ㅃ:q ㅅ:t ㅆ:t ㅇ:d "
    "ㅈ:w ㅉ:w ㅊ:c ㅋ:z ㅌ:x ㅍ:v ㅎ:g ㅏ:k ㅐ:o ㅒ:o ㅑ:i ㅓ:j "
    "ㅔ:p ㅖ:p ㅕ:u ㅗ:h ㅛ:y ㅜ:n ㅠ:b ㅡ:m ㅣ:l").split())


def latin_key(key):
    """The QWERTY key a 두벌식 jamo came from (identity otherwise)."""
    return KOREAN_TO_KEY.get(key, key)


class AttachResult(object):
    def __init__(self, action, arg=None):
        self.action = action  # detach|switch|new|exit|choose|dead|split-*|kill-pane
        self.arg = arg


DIVIDER = 2  # cells between split panes (one edge line per pane)


def split_dividers(tree, x, y, w, h):
    """The divider strip of every split, mirroring compute_rects:
    [(node, split, (x, y, w, h) of the strip, origin, span)] (0-based).
    Dragging a strip sets that node's ratio."""
    if not tree or "leaf" in tree or w <= 0 or h <= 0:
        return []
    gap = DIVIDER
    ratio = tree.get("ratio", 0.5)
    if tree["split"] == "v":
        if w <= gap + 1:
            return []
        first = max(1, int((w - gap) * ratio))
        return ([(tree, "v", (x + first, y, gap, h), x, w)]
                + split_dividers(tree["a"], x, y, first, h)
                + split_dividers(tree["b"], x + first + gap, y,
                                 max(1, w - first - gap), h))
    if h <= gap + 1:
        return []
    first = max(1, int((h - gap) * ratio))
    return ([(tree, "h", (x, y + first, w, gap), y, h)]
            + split_dividers(tree["a"], x, y, w, first)
            + split_dividers(tree["b"], x, y + first + gap, w,
                             max(1, h - first - gap)))


def drag_ratio(position, origin, span, minimum=2):
    """Ratio that puts a split's divider at `position` (0-based cell),
    keeping at least `minimum` cells on either side."""
    room = span - DIVIDER
    if room <= 2 * minimum:
        return 0.5
    first = max(minimum, min(room - minimum, position - origin))
    return round(float(first) / room, 4)


def compute_rects(tree, panes_by_id, x, y, w, h, zoomed=None):
    """Layout tree + area -> {pane_id: (x, y, w, h)} (0-based)."""
    if zoomed and zoomed in panes_by_id:
        return {zoomed: (x, y, w, h)}
    if not tree or w <= 0 or h <= 0:
        return {}
    if "leaf" in tree:
        if tree["leaf"] in panes_by_id:
            return {tree["leaf"]: (x, y, w, h)}
        return {}
    ratio = tree.get("ratio", 0.5)
    # Dividers are two cells: each neighbour owns one edge line, so the
    # focused pane's own edge can be coloured without lighting up the
    # pane on the other side.
    gap = DIVIDER
    if tree["split"] == "v":  # side by side
        first = max(1, int((w - gap) * ratio)) if w > gap + 1 else w
        rects = compute_rects(tree["a"], panes_by_id, x, y, first, h)
        rects.update(compute_rects(tree["b"], panes_by_id,
                                    x + first + gap, y,
                                    max(1, w - first - gap), h))
        return rects
    first = max(1, int((h - gap) * ratio)) if h > gap + 1 else h
    rects = compute_rects(tree["a"], panes_by_id, x, y, w, first)
    rects.update(compute_rects(tree["b"], panes_by_id, x, y + first + gap,
                                w, max(1, h - first - gap)))
    return rects


# crow-session keeps 4 MiB of output for replay; one this big was cut.
REPLAY_CUT = 4 * 1024 * 1024 - 256 * 1024


class PaneRuntime(object):
    def __init__(self, pane, window):
        self.pane = pane
        self.window = window
        self.conn = None
        self.screen = Screen()
        self.awaiting_replay = False  # next non-reset "O" frame is replay
        self.dead_code = None
        self.view_offset = 0  # wheel scrollback view; 0 = live

    @property
    def id(self):
        return self.pane["id"]

    def root(self):
        meta = self.pane.get("meta", {})
        return meta.get("session_root") or \
            self.window.get("meta", {}).get("session_root")

    def connect(self):
        self.conn = daemon_mod.Daemon.connect(self.id, root=self.root())
        return self.conn is not None

    def consume(self):
        """Apply buffered frames: (screen changed, exit code or None)."""
        changed = False
        for kind, payload in self.conn.frames():
            if kind == "O":
                if self.awaiting_replay and payload != b"\x1bc":
                    self.awaiting_replay = False
                    # The daemon keeps only the last 4 MiB: a full replay
                    # starts mid-stream, and an app that redraws only
                    # changed lines (claude) leaves just fragments.
                    self.replay_cut = len(payload) >= REPLAY_CUT
                    self.screen.feed_replay(payload)
                    # Queries in old output were answered back then —
                    # unless nothing was attached when the app started
                    # (a reverse agent launched on the server): an app
                    # that has drawn nothing yet is still waiting for
                    # them, so answer now. Old copies must never
                    # overwrite today's clipboard.
                    if not self.screen.is_blank():
                        self.screen.responses = []
                    self.screen.clipboard = []
                else:
                    self.screen.feed(payload)
                changed = True
                for response in self.screen.responses:
                    try:
                        self.conn.send("D", response)
                    except socket.error:
                        pass
                self.screen.responses = []
            elif kind == "X":
                code = struct.unpack(">I", payload[:4])[0] \
                    if len(payload) >= 4 else 0
                return changed, code
        return changed, None


class PaneCache(object):
    """Pane connections and screens kept alive between the Client runs
    of one crow process (window switch, split, zoom), so coming back
    needs no replay. A background thread keeps parked screens current."""

    def __init__(self):
        self.lock = threading.Lock()
        self.parked = {}
        self.live = set()  # pane ids the attached Client owns right now
        self.thread = None

    def park(self, runtime):
        if runtime.conn is None:
            return
        with self.lock:
            old = self.parked.pop(runtime.id, None)
            self.parked[runtime.id] = runtime
        if old is not None and old.conn is not runtime.conn:
            old.conn.close()
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()

    def take(self, pane_id):
        with self.lock:
            return self.parked.pop(pane_id, None)

    def prefetch(self, entries):
        """Connect and replay panes of windows not on screen yet.
        entries: (pane, window, (cols, rows)) with the size the pane's
        pty already has, so the replayed screen lines up."""
        for pane, window, size in entries:
            with self.lock:
                if pane["id"] in self.parked or pane["id"] in self.live:
                    continue
            runtime = PaneRuntime(pane, window)
            if size:
                runtime.screen.resize(*size)
            if not runtime.connect():
                continue
            try:
                runtime.conn.send("A")
                runtime.conn.sock.setblocking(False)
            except socket.error:
                runtime.conn.close()
                continue
            runtime.awaiting_replay = True
            self.park(runtime)

    def _drop(self, pane_id):
        runtime = self.parked.pop(pane_id, None)
        if runtime is not None:
            runtime.conn.close()

    def _run(self):
        while True:
            with self.lock:
                socks = dict((r.conn.sock, r.id)
                             for r in self.parked.values())
            if not socks:
                time.sleep(0.1)
                continue
            try:
                ready = select.select(list(socks), [], [], 0.1)[0]
            except (OSError, ValueError):  # a socket closed under us
                time.sleep(0.05)
                continue
            with self.lock:
                for sock in ready:
                    runtime = self.parked.get(socks[sock])
                    if runtime is None or runtime.conn.sock is not sock:
                        continue  # taken back by the attached client
                    try:
                        data = sock.recv(65536)
                    except BlockingIOError:
                        continue
                    except socket.error:
                        data = b""
                    if not data:
                        self._drop(runtime.id)
                        continue
                    runtime.conn.feed(data)
                    if runtime.consume()[1] is not None:
                        self._drop(runtime.id)


PANE_CACHE = PaneCache()


class Client(object):
    def __init__(self, hooks, status_provider=None,
                 explorer_root_provider=None, reverse_data_provider=None,
                 sidebar_data_provider=None, notice_provider=None,
                 windows_provider=None, host_form=None, image_target=None,
                 key_actions=None, layout_saver=None, history_provider=None,
                 messages_provider=None):
        self.hooks = hooks
        # (provider, client_root, host_ref=, local=) -> [{"id", "title",
        # "updated"}]: earlier reverse conversations, raising on failure
        self.history_provider = history_provider
        # session name -> recent agent messages [{from_label, to_label,
        # text, at}] for the session menu's log
        self.messages_provider = messages_provider
        self._history = None
        # (window_id, layout tree) -> None: persists a dragged divider
        self.layout_saver = layout_saver
        # {"list": () -> [key dict], "copy": key -> message,
        #  "delete": (key, delete_files) -> message}
        self.key_actions = key_actions or {}
        self.key_list = []
        self._pending_key = None
        # (pane meta, window meta) -> uploader(png bytes) -> path, or None
        # to pass Ctrl-V through (local panes paste images themselves).
        self.image_target = image_target
        self._paste_busy = False
        self._paste_lock = threading.Lock()
        self._paste_queue = []
        self._paste_msg = None  # (text, shown until)
        # {"keys": () -> [(label, path)], "derive": address -> name,
        #  "save": (address, port_text, identity) -> host record,
        #  raising ValueError with a message to show}
        self.host_form = host_form
        self.form = None
        self.windows_provider = windows_provider
        self.notice_provider = notice_provider
        self.status_provider = status_provider
        self.explorer_root_provider = explorer_root_provider
        self.reverse_data_provider = reverse_data_provider
        self.sidebar_data_provider = sidebar_data_provider
        self._sidebar_data = {"sessions": [], "hosts": []}
        self._sidebar_at = 0.0
        self._sidebar_rows = []
        self._host_status = {}
        self._probes_running = set()
        self._probe_dirty = False
        self.reverse_open = False
        self.reverse_stage = "provider"
        self.reverse_data = {"hosts": [], "sessions": []}
        self.reverse_sel = 0
        self.reverse_scroll = 0
        self._pending_host = None
        self._pending_local = False
        self.explorer_open = False
        self.explorer_focus = False
        self.help_open = False
        self._help_opened_at = 0.0
        self._help_full = False
        self.explorer_path = None
        self.explorer_entries = []
        self.explorer_sel = 0
        self.explorer_scroll = 0
        self._bar_buttons = []
        self._tab_buttons = []
        self._foot_buttons = []  # detach / help in the closing rule
        self._last_click = (0.0, None)
        self._resize = False
        self._session_name = ""
        self._window = None
        self._last_draw = 0.0
        self.runtimes = []
        self.active_id = None
        self.last_active_pane_id = None
        self._outer_modes = None
        self._last_bar = 0.0
        self._last_chrome = None  # what the last _render sent besides panes
        self._last_overlay = None  # what covered the panes last _render
        self._prefix_pending = False
        self._repeat_until = 0.0  # tmux repeat-time after C-b arrow
        self._early_input = b""  # keys typed during the colour probe
        self._ime_saved = None
        self._stdin_buf = b""
        self._stdin_since = 0.0

    # -- terminal helpers ---------------------------------------------------
    def _winsize(self):
        try:
            size = os.get_terminal_size()
            return size.columns, size.lines
        except OSError:
            return 80, 24

    def _sidebar_span(self):
        """(content_width, divider_x, pane_x), all 0-based columns.
        The file explorer and the sidebar share the left column: while
        the explorer is open it takes the sidebar's place."""
        cols, _ = self._winsize()
        if not (self.explorer_open or Client.sidebar_open):
            return 0, 0, 0
        content = 27 if cols >= 80 else max(16, cols // 3)
        return content, content, content + 1

    TOP = 2  # the bar (row 1) and the rule under it (row 2)
    BOTTOM = 1  # a closing rule on the last row

    def _area(self):
        cols, rows = self._winsize()
        _content, _divider, pane_x = self._sidebar_span()
        # rows 1-2: the bar and its rule; last row: the closing rule
        return pane_x, self.TOP, max(1, cols - pane_x), \
            max(1, rows - self.TOP - self.BOTTOM)

    def _rects(self):
        panes = dict((p["id"], p) for p in
                     registry_mod.window_panes(self._window))
        return compute_rects(self._window.get("layout"), panes,
                             *self._area(),
                             zoomed=self._window.get("zoomed"))

    def _runtime(self, pane_id):
        for runtime in self.runtimes:
            if runtime.id == pane_id:
                return runtime
        return None

    def _active(self):
        return self._runtime(self.active_id) or (
            self.runtimes[0] if self.runtimes else None)

    # -- attach ---------------------------------------------------------------
    PREFETCH_DELAY = 1.0

    def _prefetch(self, windows):
        """Warm PANE_CACHE with the session's other windows once this
        one is on screen, so the first switch to them is instant too."""
        entries = []
        for win in windows:
            panes = registry_mod.window_panes(win)
            rects = compute_rects(win.get("layout"),
                                  dict((p["id"], p) for p in panes),
                                  *self._area(), zoomed=win.get("zoomed"))
            for pane in panes:
                rect = rects.get(pane["id"])
                entries.append((pane, win, (rect[2], rect[3]) if rect
                                else None))
        PANE_CACHE.prefetch(entries)

    def attach(self, session_name, window, others=()):
        """Block until detach / window exit / switch / split request.
        `others`: the session's other windows, preloaded in the
        background."""
        if others:
            timer = threading.Timer(self.PREFETCH_DELAY, self._prefetch,
                                    args=(list(others),))
            timer.daemon = True
            timer.start()
        self._session_name = session_name
        self._window = window
        panes = registry_mod.window_panes(window)
        if not panes:
            raise RuntimeError("window has no panes")
        active = registry_mod.active_pane(window)
        self.active_id = active["id"] if active else panes[0]["id"]
        self.runtimes = []
        with PANE_CACHE.lock:
            PANE_CACHE.live = set(p["id"] for p in panes)
        for pane in panes:
            runtime = PaneRuntime(pane, window)
            parked = PANE_CACHE.take(pane["id"])
            if parked is not None:
                runtime.conn, runtime.screen = parked.conn, parked.screen
                runtime.screen.clipboard = []  # copied while off screen
                runtime.awaiting_replay = parked.awaiting_replay
                runtime.cached = True
            self.runtimes.append(runtime)
        missing = []
        for runtime in self.runtimes:
            if getattr(runtime, "cached", False):
                continue
            if not runtime.connect():
                code = daemon_mod.has_exited(runtime.id,
                                             root=runtime.root())
                if code is not None:
                    for other in self.runtimes:
                        if other.conn is not None:
                            PANE_CACHE.park(other)
                    return AttachResult("dead", (runtime.id, code))
                missing.append(runtime.pane["name"])
        if missing:
            raise RuntimeError("pane %s is not running" % missing[0])
        rects = self._rects()
        stdin_fd = sys.stdin.fileno()
        # Between seamless attaches the terminal stays raw (see finally):
        # the settings to restore are the ones from before the first.
        old = Client._held_tty or termios.tcgetattr(stdin_fd)
        Client._held_tty = None
        Client._connecting = None
        if Client._term_active:
            # Clicks and mouse moves made while the switch was connecting
            # were meant for the old screen: drop them.
            try:
                termios.tcflush(stdin_fd, termios.TCIFLUSH)
            except termios.error:
                pass
        self._resize = False
        old_handler = signal.signal(signal.SIGWINCH, self._on_resize)
        out = outtrace.Writer(sys.stdout.buffer)
        outtrace.install()
        outtrace.note("attach", "%s:%s" % (session_name, window.get("name")))
        result = None
        try:
            tty.setraw(stdin_fd)
            _, rows = self._winsize()
            # Reserve the last row: the outer terminal's scroll region is
            # everything above it, so nothing (scrolling, full-width
            # writes, app redraws) can ever roll over the status bar.
            region = ("\x1b[%d;%dr" % (1 + Client.TOP,
                                max(1 + Client.TOP, rows - Client.BOTTOM))).encode()
            if Client._term_active:
                # Straight back from a window switch: same screen, modes
                # still on; just wipe the old window's cells.
                out.write(b"\x1b[?25l" + region + b"\x1b[2J")
            else:
                out.write(b"\x1b[?1049h\x1b[?25l\x1b[?1002h\x1b[?1006h"
                          + region)
            Client._term_active = True
            self._last_chrome = None  # the screen was just wiped
            out.flush()
            self._probe_outer_colors(out, stdin_fd)
            for runtime in self.runtimes:
                rect = rects.get(runtime.id)
                if rect and (runtime.screen.cols, runtime.screen.rows) \
                        != (rect[2], rect[3]):
                    runtime.screen.resize(rect[2], rect[3])
                if not getattr(runtime, "cached", False):
                    runtime.awaiting_replay = True
                    runtime.conn.send("A")
                if rect:
                    runtime.conn.send_size(rect[2], rect[3])
                runtime.conn.sock.setblocking(False)
            try:
                result = self._loop(out, stdin_fd)
            except OSError as error:  # EIO writing to a dead terminal
                outtrace.dump("terminal write failed: %s" % error)
                raise
            self.last_active_pane_id = self.active_id
            return result
        finally:
            self._restore_ime()
            self.last_active_pane_id = self.active_id
            keep = result is not None and result.action != "detach"
            for runtime in self.runtimes:
                if not runtime.conn:
                    continue
                if keep and not (result.action == "dead"
                                 and result.arg[0] == runtime.id):
                    PANE_CACHE.park(runtime)
                else:
                    runtime.conn.close()
            outtrace.note("result", result.action if result else "error")
            try:
                if result is None or result.action not in self.SEAMLESS:
                    out.write(self.LEAVE)
                    Client._term_active = False
                out.flush()
            except OSError:
                Client._term_active = False
            signal.signal(signal.SIGWINCH, old_handler)
            if Client._term_active:
                # A seamless switch: stay raw (no echo) while the next
                # session connects, or mouse reports print as ^[[<35;…M.
                Client._held_tty = old
            else:
                termios.tcsetattr(stdin_fd, termios.TCSANOW, old)

    _held_tty = None  # terminal settings to restore after a seamless run
    _connecting = None  # the session a seamless switch is connecting to
    _shown = None  # the last Client that drew the screen

    @classmethod
    def show_connecting(cls, name):
        """While a switch opens its ssh tunnels, the old screen stays up:
        mark the session being opened, in orange, in the sidebar and the
        closing rule, instead of a frozen screen."""
        cls._connecting = name
        shown = cls._shown
        if not cls._term_active or shown is None:
            return
        try:
            shown._sidebar_at = 0.0
            shown._refresh_sidebar()
            data = shown._sidebar_chunk() + shown._rule_chunk()
            sys.stdout.buffer.write(b"\x1b[?25l" + data)
            sys.stdout.buffer.flush()
        except Exception:
            pass

    _colors_probed = False  # class-wide: once per crow process
    # Results that re-attach right away without printing anything: the
    # outer terminal stays in the alternate screen with crow's modes on
    # (toggling it per window switch is churn Terminal.app doesn't need).
    SEAMLESS = ("switch", "switch-session", "split-v", "split-h", "zoom",
                "new", "open-file", "ssh-connect", "host-disconnect",
                "new-session", "rename-window", "rename-session",
                "kill-pane", "kill-session", "kill-window", "move-pane")
    _term_active = False
    LEAVE = (b"\x1b[r\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l"
             b"\x1b[?2004l\x1b[?1l\x1b[?25h\x1b[?1049l")

    @classmethod
    def leave_terminal(cls):
        """Undo the alternate screen + modes if a seamless switch left
        them on and no attach followed (error between runs)."""
        cls._connecting = None
        if cls._held_tty is not None:
            try:
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW,
                                  cls._held_tty)
            except (termios.error, ValueError, OSError):
                pass
            cls._held_tty = None
        if cls._term_active:
            cls._term_active = False
            sys.stdout.buffer.write(cls.LEAVE)
            sys.stdout.buffer.flush()

    def _probe_outer_colors(self, out, stdin_fd):
        """Ask the real terminal for its default fg/bg (OSC 10/11) so
        panes asking the same get the truth, not a dark-theme guess."""
        if Client._colors_probed:
            return
        Client._colors_probed = True
        out.write(b"\x1b]10;?\x07\x1b]11;?\x07")
        out.flush()
        buf, deadline, colours = b"", time.time() + 0.3, {}
        while len(colours) < 2 and time.time() < deadline:
            if not select.select([stdin_fd], [], [],
                                 max(0, deadline - time.time()))[0]:
                break
            buf += os.read(stdin_fd, 4096)
            for match in OSC_COLOUR_RE.finditer(buf):
                colours[match.group(1).decode()] = match.group(2).decode()
        Screen.term_colors = colours
        self._early_input = OSC_COLOUR_RE.sub(b"", buf)

    def _on_resize(self, _signo, _frame):
        self._resize = True

    # -- layout / focus ---------------------------------------------------------
    def _apply_sizes(self, rects):
        for runtime in self.runtimes:
            rect = rects.get(runtime.id)
            if not rect:
                continue
            if (runtime.screen.cols, runtime.screen.rows) != (rect[2],
                                                              rect[3]):
                runtime.screen.resize(rect[2], rect[3])
                try:
                    runtime.conn.send_size(rect[2], rect[3])
                except socket.error:
                    pass

    def _focus(self, pane_id):
        if pane_id != self.active_id and self._runtime(pane_id):
            self.active_id = pane_id
            return True
        return False

    def _focus_direction(self, direction, rects):
        active = rects.get(self.active_id)
        if not active:
            return False
        ax, ay, aw, ah = active
        best, best_score = None, None
        for pane_id, (x, y, w, h) in rects.items():
            if pane_id == self.active_id:
                continue
            if direction == "left" and x + w <= ax:
                gap, overlap = ax - (x + w), min(ay + ah, y + h) - max(ay, y)
            elif direction == "right" and x >= ax + aw:
                gap, overlap = x - (ax + aw), min(ay + ah, y + h) - max(ay, y)
            elif direction == "up" and y + h <= ay:
                gap, overlap = ay - (y + h), min(ax + aw, x + w) - max(ax, x)
            elif direction == "down" and y >= ay + ah:
                gap, overlap = y - (ay + ah), min(ax + aw, x + w) - max(ax, x)
            else:
                continue
            score = (gap, -max(overlap, -999))
            if best_score is None or score < best_score:
                best, best_score = pane_id, score
        return self._focus(best) if best else False

    def _focus_cycle(self, rects):
        ids = [p for p in rects if self._runtime(p)]
        ids.sort(key=lambda p: (rects[p][1], rects[p][0]))
        if self.active_id in ids and len(ids) > 1:
            return self._focus(ids[(ids.index(self.active_id) + 1)
                                   % len(ids)])
        return False

    # -- sidebar (always visible) ---------------------------------------------
    @staticmethod
    def _fit(text, width):
        out, used = "", 0
        for char in text:
            w = char_width(char)
            if used + w > width:
                break
            out += char
            used += w
        return out + " " * max(0, width - used), used

    @staticmethod
    def _width(text):
        return sum(char_width(char) for char in text)

    def _pad(self, text, width, fill=" "):
        """Truncate + pad by *display* width (len() lies for Korean)."""
        out, used = "", 0
        for char in text:
            w = char_width(char)
            if used + w > width:
                break
            out += char
            used += w
        return out + fill * (width - used)

    @staticmethod
    def classify_probe_error(stderr):
        text = (stderr or "").lower()
        if "permission denied" in text:
            return "연결 실패 (인증 오류)"
        if "host key verification" in text:
            return "연결 실패 (호스트 키)"
        if "timed out" in text or "timeout" in text:
            return "연결 실패 (시간 초과)"
        if "could not resolve" in text or "name or service" in text \
                or "nodename" in text:
            return "연결 실패 (주소 확인 불가)"
        if "connection refused" in text:
            return "연결 실패 (연결 거부)"
        if "no route" in text or "unreachable" in text:
            return "연결 실패 (도달 불가)"
        return "연결 실패"

    def _refresh_sidebar(self):
        if not self.sidebar_data_provider:
            return
        now = time.time()
        if now - self._sidebar_at < 1.0:
            return
        self._sidebar_at = now
        try:
            self._sidebar_data = self.sidebar_data_provider() \
                or {"sessions": [], "hosts": []}
        except Exception:
            pass

    # Class-wide: survives the new Client run_attach builds on every
    # window / session switch.
    sidebar_open = True

    def _toggle_sidebar(self):
        if self.explorer_open:  # the two share the left side
            self.explorer_open = False
            Client.sidebar_open = True
        else:
            Client.sidebar_open = not Client.sidebar_open
        self._focus_dirty = True

    def _sidebar_chunk(self):
        if self.explorer_open or not Client.sidebar_open:
            self._sidebar_rows = []
            return b""
        self._refresh_sidebar()
        content, divider, _pane_x = self._sidebar_span()
        _x, _y, _w, area_h = self._area()
        data = self._sidebar_data
        tone = {"32": theme.OK, "31": theme.ERR, "33": theme.WARN,
                "37": theme.MUTED}
        plain = theme.TEXT
        heading = theme.MUTED
        action_style = theme.ACCENT
        lines = []  # (text, style, action)
        def mark(status, tone_style):
            """(right-hand text, style): a dot alone when all is well, the
            word too when it isn't."""
            if not status:
                return "", plain
            if "실패" in status or "끊김" in status:
                return "✗ " + status.replace("연결 ", ""), theme.ERR
            if status == "종료":
                return "○ 종료", theme.MUTED
            if tone_style == theme.OK:
                return "●", theme.OK
            return "● " + status, tone_style
        def session_line(session):
            current = session.get("current")
            status = session.get("status", "")
            if session["name"] == Client._connecting:
                status = "연결 중"
            right, right_style = mark(
                status, theme.STATE_TONE.get(status, theme.MUTED))
            if session.get("unread"):  # agent messages not read yet
                right, right_style = "✉ %d %s" % (session["unread"],
                                                  right), theme.ACCENT
            action = ("current-session", session["name"]) if current \
                else ("switch-session", session["name"])
            lines.append(((("▌ " if current else "  ") + session["name"],
                           right, right_style),
                          theme.ACCENT_BOLD if current else plain, action))

        def section_end():  # a little air, then a line to the divider
            lines.append(("", plain, None))
            lines.append((RULE, theme.LINE, None))

        sessions = data.get("sessions", [])

        def reverse_host(session):
            host = session.get("host")
            if session.get("kind", "").endswith("-local"):
                return "로컬 샌드박스"
            return host[0] if host else "?"
        groups = [(" 로컬 세션", [x for x in sessions if not (
            x.get("kind", "local").startswith("reverse")
            or x.get("kind") == "ssh")])]
        hosts_seen = []
        for session in sessions:
            if session.get("kind", "").startswith("reverse") and \
                    reverse_host(session) not in hosts_seen:
                hosts_seen.append(reverse_host(session))
        for where in hosts_seen:  # one section per host it runs on
            groups.append((" 리버스 · %s" % where, [
                x for x in sessions
                if x.get("kind", "").startswith("reverse")
                and reverse_host(x) == where]))
        ssh = [x for x in sessions if x.get("kind") == "ssh"]
        if ssh:
            groups.append((" 원격 세션 · SSH", ssh))
        for number, (title, group) in enumerate(groups):
            if number:
                section_end()
            if title == " 로컬 세션":  # its + makes a new one
                lines.append(((title, "+", action_style), heading,
                              ("new-session", None)))
            else:
                lines.append((title, heading, None))
            for session in group:
                session_line(session)
        # Hosts and keys sit at the bottom, apart from the sessions.
        bottom = [(RULE, theme.LINE, None),
                  ((" 호스트", "+", action_style), heading,
                   ("add-host", None))]
        # No connection state on hosts: finding it meant opening another
        # ssh connection every 30 s, and a server that caps connections
        # per address then showed a host in use as 실패 (거부). Sessions
        # carry the state that matters.
        for host in data.get("hosts", []):
            bottom.append(("  " + host.get("name", "?"), plain,
                           ("reverse-host", host)))
        keys = data.get("keys", [])
        bottom += [("", plain, None), (RULE, theme.LINE, None),
                   (("  SSH 키 관리…", "%d" % len(keys) if keys else "",
                     theme.MUTED), action_style, ("keys", None))]
        if len(lines) + len(bottom) + 1 > area_h:  # too long: drop the air
            lines = [x for x in lines if x[0] is not GAP]
            bottom = [x for x in bottom if x[0] is not GAP]
        room = area_h - len(lines) - len(bottom)
        lines += [("", plain, None)] * max(1, room) + bottom
        items = []
        for _text, _style, action in lines:  # RULE rows have no action
            if action and (not items or self._action_key(items[-1])
                           != self._action_key(action)):
                items.append(action)
        self._sidebar_items = items
        picked = None
        if self.sidebar_focus and items:
            keys = [self._action_key(a) for a in items]
            if self._sidebar_pick in keys:
                self._sidebar_sel = keys.index(self._sidebar_pick)
            self._sidebar_sel = max(0, min(self._sidebar_sel,
                                           len(items) - 1))
            picked = keys[self._sidebar_sel]
            self._sidebar_pick = picked
        out = []
        self._sidebar_rows = []
        for row in range(area_h):
            text, style, action = lines[row] if row < len(lines) \
                else ("", plain, None)
            if picked is not None and action and \
                    self._action_key(action) == picked:
                style = theme.SELECTED
            if text is GAP:
                text = ""
            if text is RULE:  # a section break that meets the divider
                out.append(("\x1b[%d;1H" % (row + 1 + self.TOP)).encode()
                           + theme.besc(theme.LINE)
                           + ("─" * content + "┤").encode() + b"\x1b[0m")
                continue
            right, right_style = "", style
            if isinstance(text, tuple):
                text, right, right_style = text
                if style == theme.SELECTED:
                    right_style = style
            right = right[:max(0, content - 4)]
            right_w = self._width(right) + 1 if right else 0
            fitted, _used = self._fit(text, content - right_w)
            if right:
                fitted += theme.esc(right_style) + right + " "
            out.append(("\x1b[%d;1H\x1b[%sm" % (row + 1 + self.TOP,
                                                  style)).encode()
                       + fitted.encode()
                       + theme.besc(theme.LINE) + "│".encode() + b"\x1b[0m")
            if action:
                self._sidebar_rows.append((row, action))
        return b"".join(out)

    # Section titles carry these actions as a + at their right end: only
    # the + answers a click, so a click near the list never adds anything.
    PLUS_ACTIONS = ("new-session", "add-host")

    def _sidebar_click(self, gy, gx=None):
        for row, action in self._sidebar_rows:
            if row == gy - 1 - self.TOP:
                if action[0] in self.PLUS_ACTIONS and gx is not None:
                    plus = self._sidebar_span()[0] - 1  # 1-based column
                    if not plus - 1 <= gx <= plus + 1:
                        return None
                return self._sidebar_activate(action)
        return None

    def _sidebar_menu(self, gx, gy):
        """Right-click in the sidebar: session menu, or a host's menu."""
        for row, action in self._sidebar_rows:
            if row != gy - 1 - self.TOP:
                continue
            kind, arg = action
            gx = self._beside_sidebar()  # never over the list itself
            if kind in ("switch-session", "current-session"):
                self._session_menu(arg, kind == "current-session", gx, gy)
            elif kind == "reverse-host":
                self._host_menu(arg, gx, gy)
            return

    def _beside_sidebar(self):
        """1-based column for a popup opened from the sidebar: its left
        edge sits on the sidebar's divider, so the list stays in view."""
        return self._sidebar_span()[1] + 1

    def _sidebar_row_of(self, action):
        key = self._action_key(action)
        for row, item in self._sidebar_rows:
            if self._action_key(item) == key:
                return row + 1 + self.TOP
        return 1

    def _sidebar_activate(self, action):
        kind, arg = action
        if kind == "switch-session":
            return AttachResult("switch-session", arg)
        if kind == "new-session":
            self.sidebar_focus = False
            return AttachResult("new-session", self._active_cwd())
        if kind == "reverse-host":  # the same popup a session gets
            self._host_menu(arg, self._beside_sidebar(),
                            self._sidebar_row_of(action))
        elif kind == "add-host":
            self._open_host_form()
        elif kind in ("key", "keys"):
            self._open_keys(arg)
        elif kind == "key-generate":
            return AttachResult("key-generate", None)
        return None

    @staticmethod
    def _action_key(action):
        kind, arg = action
        if isinstance(arg, dict):
            arg = arg.get("name") or arg.get("path")
        return kind, arg

    # Keyboard focus on the left sidebar (C-b h). Panels and the host
    # form opened from it take the keys first; closing them lands back
    # here.
    sidebar_focus = False
    _sidebar_sel = 0
    _sidebar_pick = None
    _sidebar_items = ()

    def _focus_sidebar(self):
        if self.explorer_open:
            self.explorer_open = False
        Client.sidebar_open = True
        self.sidebar_focus = True
        self._sidebar_pick = None
        hosts = self._sidebar_data.get("hosts") or []
        self._sidebar_sel = 0
        if hosts:
            self._sidebar_pick = ("reverse-host", hosts[0].get("name"))
        else:
            self._sidebar_pick = ("add-host", None)
        if self._ime_saved is None:
            self._ime_saved = imswitch.to_latin()
        self._focus_dirty = True

    def _leave_sidebar(self):
        self.sidebar_focus = False
        self._focus_dirty = True

    def _sidebar_key(self, unit):
        items = list(self._sidebar_items)
        if not Client.sidebar_open or self.explorer_open:
            self._leave_sidebar()
            return None
        self._focus_dirty = True
        key = None if unit.startswith(b"\x1b") and len(unit) > 1 else \
            latin_key(unit.decode(errors="ignore"))
        final = unit[-1:] if unit.startswith(b"\x1b[") or \
            unit.startswith(b"\x1bO") else b""
        step = -1 if final == b"A" or key == "k" else \
            1 if final == b"B" or key == "j" else 0
        if step and items:
            self._sidebar_sel = (self._sidebar_sel + step) % len(items)
            self._sidebar_pick = self._action_key(items[self._sidebar_sel])
            return None
        if key in ("\x1b", "q") or final == b"D" or key == "h":
            self._leave_sidebar()
            return None
        if not items:
            return None
        action = items[min(self._sidebar_sel, len(items) - 1)]
        if key in ("\r", "\n", "l", " ") or final == b"C":
            return self._sidebar_activate(action)
        if action[0] in ("switch-session", "current-session"):
            self._menu_at = (3, self._sidebar_row_of(action))
            if key in ("d", "x"):
                self._confirm_kill_session(action[1])
                return None
            if key in ("e", "r"):
                self._rename_session_prompt(action[1])
                return None
        if key == "a":
            self._open_host_form()
        elif action[0] == "reverse-host" and key == "e":
            self._open_host_form(action[1])
        elif action[0] == "reverse-host" and key in ("d", "x"):
            self._open_reverse_for_host(action[1])
            self.reverse_stage = "host-delete"
        elif action[0] == "reverse-host" and key == "s":
            return AttachResult("ssh-connect", action[1])
        return None

    def _open_keys(self, key=None):
        """Key manager in the right panel: list → one key's actions."""
        self.explorer_open = False
        self.help_open = False
        self._load_keys()
        self._pending_key = None
        self.reverse_stage = "keys"
        if key:
            found = next((k for k in self.key_list
                          if k["path"] == key.get("path")), None)
            if found:
                self._pending_key = found
                self.reverse_stage = "key"
        self.reverse_sel = 0
        self.reverse_scroll = 0
        self.reverse_open = True
        self._focus_dirty = True

    def _load_keys(self):
        try:
            self.key_list = self.key_actions["list"]() \
                if "list" in self.key_actions else []
        except Exception:
            self.key_list = []

    def _open_reverse_for_host(self, host):
        self._toggle_reverse()  # opens (loads fresh panel data)
        if not self.reverse_open:
            self._toggle_reverse()
        self._pending_host = host
        self._pending_local = False
        self.reverse_stage = "menu"
        self.reverse_sel = 0
        self._focus_dirty = True

    # -- status bar -----------------------------------------------------------
    FILES_LABEL = " Files "
    HOSTS_LABEL = " Hosts "
    BUTTON_STYLE = theme.besc(theme.ACCENT)
    BUTTON_ON_STYLE = theme.besc(theme.SELECTED)

    BAR_STYLE = theme.besc(theme.MUTED)
    TAB_STYLE = theme.besc(theme.MUTED)
    TAB_CURRENT_STYLE = theme.besc(theme.SELECTED)
    SESSION_STYLE = theme.besc(theme.ACCENT_BOLD)

    def _bar_text(self, width=None):
        """Left (session) and right (clock / hints) halves of the bar."""
        if self.status_provider:
            left = self.status_provider()
        else:
            left = " crow-cli | %s " % self._session_name
        if self._paste_msg and time.time() < self._paste_msg[1]:
            left = " %s " % self._paste_msg[0]
        right = " %s · C-b d detach · C-b ? help " % time.strftime("%H:%M")
        if self.sidebar_focus and not self.reverse_open and self.form is None:
            right = " ↑↓ 이동 · Enter 열기 · a 추가 · e 수정 · d 삭제 · " \
                "s SSH · Esc 나가기 "
        cols = width if width is not None else self._winsize()[0]
        if self._width(left) + self._width(right) > cols:
            # Shrink the hints before truncating session/window names.
            right = " %s " % time.strftime("%H:%M")
        return left, right

    def _window_tabs(self):
        if not self.windows_provider:
            return []
        return [(" %d %s " % (i, name), current)
                for i, (name, current) in enumerate(self.windows_provider())]

    # -- rendering -------------------------------------------------------------
    def _render(self, out, rects, force=False):
        active = self._active()
        # Popups, help, forms and the host panel sit on top of the panes:
        # whenever one opens, closes, moves or changes size, the panes
        # under it are redrawn whole, or its cells stay behind.
        overlay = self._overlay_shape()
        if overlay != self._last_overlay:
            force = True
            self._last_overlay = overlay
        chunks = []
        for runtime in self.runtimes:
            rect = rects.get(runtime.id)
            if not rect:
                continue
            x, y, w, h = rect
            scrolled = runtime.view_offset > 0
            rows = range(h) if (force or scrolled) else \
                sorted(runtime.screen.dirty)
            visible = runtime.screen.lines_for_view(runtime.view_offset)
            picked = self._selected_spans(runtime)
            for row in rows:
                if row >= h or row >= len(visible):
                    continue
                chunks.append(("\x1b[%d;%dH" % (y + row + 1, x + 1)).encode())
                attr = DEFAULT_ATTR
                line = visible[row]
                span = picked.get(row) if picked else None
                for col, cell in enumerate(line):
                    if cell[0] == "":  # wide-char continuation
                        continue
                    cell_attr = cell[1]
                    if span and span[0] <= col <= span[1]:
                        cell_attr = cell_attr[:6] + (not cell_attr[6],) \
                            + cell_attr[7:]
                    if cell_attr != attr:
                        chunks.append(sgr_for(cell_attr, attr))
                        attr = cell_attr
                    chunks.append(cell[0].encode(errors="replace"))
                if attr != DEFAULT_ATTR:
                    chunks.append(b"\x1b[0m")
            runtime.screen.mark_clean()
        panes_drawn = bool(chunks)
        # The frame around the panes (sidebar, borders, bars) lies outside
        # every pane rect, so pane output never covers it: each part is
        # sent only when it changed. Resending all of it (~8 KB) on every
        # keystroke and spinner tick kept Terminal.app redrawing the whole
        # window, which is where its crashes happen. Popups lie over the
        # panes, so they go out again whenever panes were drawn.
        frame = [("sidebar", self._sidebar_chunk()),
                 ("borders", self._borders(rects)),
                 ("explorer", self._explorer_chunk()
                  if self.explorer_open else b""),
                 ("bar", self._bar_chunk())]
        overlays = [self._reverse_chunk() if self.reverse_open else b"",
                    self._help_chunk() if self.help_open else b"",
                    self._form_chunk() if self.form is not None else b"",
                    self._menu_chunk() if self.menu is not None else b""]
        last = self._last_chrome or {}
        sent = [b"".join(chunks)]
        for name, data in frame:
            if force or last.get(name) != data:
                sent.append(data)
        overlay = b"".join(overlays)
        if force or panes_drawn or last.get("overlay") != overlay:
            sent.append(overlay)
        cursor = self._cursor_chunk(rects)
        if len(sent) > 1 or panes_drawn or last.get("cursor") != cursor:
            sent.append(cursor)
            out.write(b"".join(sent))
            out.flush()
        self._last_chrome = dict(frame, overlay=overlay, cursor=cursor)
        self._last_draw = time.time()
        Client._shown = self
        self._last_bar = self._last_draw

    def _bar_chunk(self):
        """The bar on the first row and a rule under it that sets it
        apart from the panes. No save/restore-cursor and no erase-line:
        the text is padded to full width and the scroll region already
        guarantees the rows, so repainting is idempotent and flicker-free.
        Cursor placement is the caller's job (_cursor_chunk)."""
        return self._top_bar() + self._rule_chunk()

    def _top_bar(self):
        """Hosts │ Files │ window tabs +"""
        cols, _rows = self._winsize()
        hosts_open = Client.sidebar_open and not self.explorer_open
        # Same shape as the window tabs: equal padding, │ between, and
        # only the open one is a chip.
        hosts, files = self.HOSTS_LABEL, self.FILES_LABEL
        tabs = self._window_tabs()  # session and hints: the closing rule

        body, col = [], 1  # col: 1-based column of the next cell
        bar = []

        def put(style, text, action=None):
            nonlocal col
            width = self._width(text)
            if col + width - 1 > cols:
                return False
            body.append(theme.besc(style) + text.encode(errors="replace"))
            if action is not None:
                bar.append((col, col + width, action))
            col += width
            return True
        put(theme.SELECTED if hosts_open else theme.TEXT, hosts, "sidebar")
        put(theme.LINE, "│")
        put(theme.SELECTED if self.explorer_open else theme.TEXT, files,
            "explorer")
        tab_hits = []
        limit = cols
        # The tabs sit over the panes: their │ shares the column of the
        # left panel's edge, so that line runs up into the bar.
        edge = self._area()[0]  # 1-based column of the panel's edge
        if tabs and col <= edge <= limit:
            body.append(theme.besc(theme.TEXT) + b" " * (edge - col))
            col = edge
        if tabs and col + 1 <= limit:
            put(theme.LINE, "│")
        for index, (label, current) in enumerate(tabs):
            if col + self._width(label) + 3 > limit:
                break
            if index:
                put(theme.LINE, "│")
            start = col
            put(theme.SELECTED if current else theme.TEXT, label)
            tab_hits.append((start, col, ("window", index)))
        if self.windows_provider and col + 3 <= limit + 1:
            tab_hits.append((col, col + 3, "new-window"))
            put(theme.ACCENT, " + ")
        body.append(theme.besc(theme.MUTED) + b" " * max(0, cols - col + 1))
        self._bar_buttons = bar
        self._tab_buttons = tab_hits
        return b"\x1b[1;1H" + b"".join(body) + b"\x1b[0m"

    NOTICE_TIME = 10.0  # seconds a failure stays in the closing rule

    def _fresh_notice(self):
        """The current failure text while it is new, else None."""
        text = None
        if self.notice_provider:
            try:
                text = self.notice_provider()
            except Exception:
                text = None
        if not text:
            self._notice_seen = None
            return None
        if not self._notice_seen or self._notice_seen[0] != text:
            self._notice_seen = (text, time.time())
        if time.time() - self._notice_seen[1] > self.NOTICE_TIME:
            return None
        return str(text).replace("\n", " ")

    _notice_seen = None

    def _rule_chunk(self):
        """Row 2 and the last row: full-width lines that frame the panes.
        Every vertical line (the sidebar's divider, the borders between
        panes) meets them with ┬ / ┴, so no line ends in mid-air."""
        cols, rows = self._winsize()
        top, bottom = ["─"] * cols, ["─"] * cols
        content, divider, _pane_x = self._sidebar_span()
        if content:  # the Hosts or Files panel's divider
            if 0 <= divider < cols:
                top[divider], bottom[divider] = "┬", "┴"
        try:
            rects = self._rects() if len(self.runtimes) > 1 else {}
        except Exception:  # no window yet (unit tests, early paint)
            rects = {}
        area_x, area_y, area_w, area_h = self._area()
        for x, y, w, h in rects.values():
            edges = ([x - 1] if x > area_x else []) + \
                ([x + w] if x + w < area_x + area_w else [])
            for edge in edges:  # each pane's own edge line(s)
                if not 0 <= edge < cols:
                    continue
                if y == area_y:
                    top[edge] = "┬"
                if y + h == area_y + area_h:
                    bottom[edge] = "┴"
        line = theme.besc(theme.LINE)
        # The closing rule carries where you are at its start and the
        # clock and key hints near its end.
        where, hints = self._bar_text(cols)
        where = where.strip()
        where = " %s " % where if where else ""
        place_style = theme.ACCENT_BOLD
        notice = self._fresh_notice()
        if Client._connecting:
            where, place_style = " ◐ %s 연결 중… " % Client._connecting, \
                theme.WARN
        elif notice:  # a small failure: one red line for a few seconds
            where, place_style = " ✗ %s " % notice, theme.ERR
        foot = []
        if self._width(where) + self._width(hints) + 3 > cols:
            hints = ""
        if self._width(where) + 2 > cols:
            where = self._pad(where, max(0, cols - 2)) if cols > 2 else ""
        lead = 1 + self._width(where)  # ─ then the session
        if where:
            bottom = bottom[:1] + [""] * self._width(where) + bottom[lead:]

        if hints:
            start = cols - self._width(hints) - 1  # 0-based, one ─ after
            tail = (theme.besc(theme.MUTED) + hints.encode(errors="replace")
                    + line + "─".encode())
            for word, action in (("C-b d detach", "detach"),
                                 ("C-b ? help", "help")):
                if word in hints:
                    x0 = start + 1 + self._width(hints[:hints.index(word)])
                    foot.append((x0, x0 + self._width(word), action))
            body = bottom[:start]
        else:
            body, tail = bottom, b""
        bottom_bytes = (body[0].encode() + theme.besc(place_style)
                        + where.encode(errors="replace") + line
                        + "".join(body[lead:]).encode() + tail) \
            if where and body else "".join(body).encode() + tail
        self._foot_buttons = foot
        return (b"\x1b[2;1H" + line + "".join(top).encode()
                + ("\x1b[%d;1H" % rows).encode() + line
                + bottom_bytes + b"\x1b[0m")

    def _cursor_chunk(self, rects):
        """Outer modes + real cursor position follow the active pane."""
        active = self._active()
        if active is None:
            return b"\x1b[1;1H\x1b[?25l"
        chunks = []
        rect = rects.get(active.id)
        screen = active.screen
        modes = (screen.app_cursor, screen.bracketed_paste)
        if modes != self._outer_modes:
            self._outer_modes = modes
            chunks.append(b"\x1b[?1" + (b"h" if modes[0] else b"l"))
            chunks.append(b"\x1b[?2004" + (b"h" if modes[1] else b"l"))
        if self.form is not None and self.form.get("cursor"):
            row, col = self.form["cursor"]
            chunks.append(("\x1b[%d;%dH\x1b[?25h" % (row, col)).encode())
            return b"".join(chunks)
        # Even hidden, the real cursor must sit somewhere sane: the IME
        # draws its composition there, and Terminal.app crashes drawing
        # it at the bar's last column (pending wrap) or mid-wide-char.
        chunks.append(self._park_cursor(rect, screen))
        if rect and screen.cursor_visible and active.view_offset == 0 \
                and not ((self.explorer_open and self.explorer_focus)
                        or self.reverse_open or self.help_open
                        or self.sidebar_focus or self.form is not None
                        or self.menu is not None):
            chunks.append(b"\x1b[?25h")
        else:
            chunks.append(b"\x1b[?25l")
        return b"".join(chunks)

    @staticmethod
    def _park_cursor(rect, screen):
        if not rect:
            return b"\x1b[1;1H"
        y = max(0, min(screen.cy, rect[3] - 1, screen.rows - 1))
        x = max(0, min(screen.cx, rect[2] - 1, screen.cols - 1))
        line = screen.grid[y]
        while x > 0 and line[x][0] == "":  # right half of a wide char
            x -= 1
        return ("\x1b[%d;%dH" % (rect[1] + y + 1, rect[0] + x + 1)).encode()

    def _repaint_bar(self, out, rects):
        out.write(self._bar_chunk() + self._cursor_chunk(rects))
        out.flush()
        self._last_bar = time.time()

    def _borders(self, rects):
        """Each pane draws its own thin edge line on the side(s) facing a
        neighbour; only the focused pane's lines are coloured. Lines live
        in the divider cells, never on top of pane content."""
        if len(rects) < 2:
            return b""
        area_x, area_y, area_w, area_h = self._area()
        out = []
        for pane_id, (x, y, w, h) in rects.items():
            style = theme.besc(theme.ACCENT) if pane_id == self.active_id \
                else theme.besc(theme.LINE)
            left, right = x > area_x, x + w < area_x + area_w
            top, bottom = y > area_y, y + h < area_y + area_h
            # Box-drawing glyphs only: Terminal.app draws block elements
            # (▕ ▔ …) shorter than a row, so they come out dashed. Every line
            # sits mid-cell, so each pane's corners close cleanly.
            cells = []
            if left:
                cells += [(x - 1, row, "│") for row in range(y, y + h)]
            if right:
                cells += [(x + w, row, "│") for row in range(y, y + h)]
            if top:
                cells += [(col, y - 1, "─") for col in range(x, x + w)]
            if bottom:
                cells += [(col, y + h, "─") for col in range(x, x + w)]
            for has, cx, cy, char in ((left and top, x - 1, y - 1, "╭"),
                                      (right and top, x + w, y - 1, "╮"),
                                      (left and bottom, x - 1, y + h, "╰"),
                                      (right and bottom, x + w, y + h, "╯")):
                if has:
                    cells.append((cx, cy, char))
            for cx, cy, char in cells:
                out.append(("\x1b[%d;%dH" % (cy + 1, cx + 1)).encode()
                           + style + char.encode() + b"\x1b[0m")
        return b"".join(out)

    # -- main loop ---------------------------------------------------------------
    # A pane still blank this long after attach (or whose replay was cut
    # short) gets its PTY shrunk by a row and restored: a real size change makes the app repaint. A
    # same-size SIGWINCH is not enough (Node TUIs like claude ignore it)
    # and a replay cut mid-stream can leave nothing drawn.
    NUDGE_DELAY = 0.6
    NUDGE_HOLD = 0.15

    def _nudge_tick(self, rects, now):
        """Called every loop turn; runs the blank-pane nudge once."""
        if self._nudge_at is not None and now >= self._nudge_at:
            self._nudge_at = None
            for runtime in self.runtimes:
                rect = rects.get(runtime.id)
                if not rect or rect[3] < 3 or runtime.conn is None or \
                        not (runtime.screen.is_blank() or
                             getattr(runtime, "replay_cut", False)):
                    continue
                runtime.replay_cut = False
                try:
                    runtime.conn.send_size(rect[2], rect[3] - 1)
                except socket.error:
                    continue
                self._nudged.append(runtime)
            if self._nudged:
                self._unnudge_at = now + self.NUDGE_HOLD
        if self._unnudge_at is not None and now >= self._unnudge_at:
            self._unnudge_at = None
            for runtime in self._nudged:
                rect = rects.get(runtime.id)
                if rect:
                    try:
                        runtime.conn.send_size(rect[2], rect[3])
                    except socket.error:
                        pass
            self._nudged = []

    _nudge_at = None
    _unnudge_at = None

    def _loop(self, out, stdin_fd):
        self._out = out
        rects = self._rects()
        self._nudge_at = time.time() + self.NUDGE_DELAY
        self._unnudge_at = None
        self._nudged = []
        self._render(out, rects, force=True)
        sockets = dict((r.conn.sock, r) for r in self.runtimes)
        if self._early_input:
            early, self._early_input = self._early_input, b""
            result = self._input(early, rects)
            if result is not None:
                return result
        paint_due = False  # coalesce pane output into ~60fps paints
        while True:
            if self._resize:
                self._resize = False
                rects = self._rects()
                self._apply_sizes(rects)
                _, rows = self._winsize()
                out.write(("\x1b[%d;%dr" % (1 + Client.TOP,
                                max(1 + Client.TOP, rows - Client.BOTTOM))).encode())
                out.flush()
                self._render(out, rects, force=True)
            if self._help_animating() or self._form_animating():
                paint_due = True
            self._nudge_tick(rects, time.time())
            if self._paste_queue:
                self._flush_pastes()
            watch = list(sockets) + [stdin_fd]
            # While a paint is pending, poll fast so a burst of small
            # socket chunks (agent TUIs redraw in many writes, worse
            # over forwarded ssh) lands in ONE paint instead of showing
            # every torn intermediate frame.
            ready, _, _ = select.select(
                watch, [], [], 0.004 if paint_due else 0.05)
            changed = False
            for sock in [s for s in ready if s != stdin_fd]:
                runtime = sockets[sock]
                try:
                    data = sock.recv(65536)
                except socket.error:
                    data = b""
                if not data:
                    return AttachResult(
                        "dead", (runtime.id,
                                 daemon_mod.has_exited(
                                     runtime.id, root=runtime.root())))
                runtime.conn.feed(data)
                fed, code = runtime.consume()
                changed = changed or fed
                if runtime.screen.clipboard:
                    self._set_clipboard(out, runtime.screen.clipboard[-1])
                    runtime.screen.clipboard = []
                if code is not None:
                    return AttachResult("dead", (runtime.id, code))
            if changed:
                paint_due = True
            if paint_due and time.time() - self._last_draw >= 0.016:
                self._render(out, rects)
                paint_due = False
            if stdin_fd in ready:
                try:
                    data = os.read(stdin_fd, 65536)
                except OSError:  # EIO: the terminal went away
                    data = b""
                if not data:
                    # Terminal window/app gone (crash or close): keep the
                    # flight recorder before anything else can fail.
                    outtrace.dump("terminal input closed")
                    return AttachResult("detach")
                outtrace.typed(data)
                result = self._input(data, rects)
                if result is not None:
                    return result
                if self._focus_dirty:
                    new_rects = self._rects()
                    if new_rects != rects:
                        rects = new_rects
                        self._apply_sizes(rects)
                    self._render(out, rects, force=True)
                    paint_due = False
            if paint_due and time.time() - self._last_draw >= 0.1:
                # A pane went quiet mid-burst: don't leave a stale frame.
                self._render(out, rects)
                paint_due = False
            if not changed and not paint_due and (self._probe_dirty
                                or time.time() - self._last_bar >= 0.5):
                # Sidebar connection states + bar clock stay fresh even
                # between output bursts (scroll region keeps the bar
                # itself from ever being overwritten).
                self._probe_dirty = False
                self._render(out, rects)
            elif self._input_overdue():
                # A key press (Esc, Alt+]), not the start of a sequence.
                result = self._input(b"", rects, flush_esc=True)
                if result is not None:
                    return result
                paint_due = True  # Esc closed something: show it now

    _focus_dirty = False

    # -- input ---------------------------------------------------------------------
    def _input(self, data, rects, flush_esc=False):
        self._focus_dirty = False
        waiting = bool(self._stdin_buf)
        self._stdin_buf += data
        units = []
        if flush_esc and self._stdin_buf:
            # The rest never came, so it was a key: Esc, Alt+], Alt+[ ...
            size = 2 if self._stdin_buf[:1] == b"\x1b" else 1
            units.append(self._stdin_buf[:size])
            self._stdin_buf = self._stdin_buf[size:]
        while self._stdin_buf:
            unit = self._parse_unit(self._stdin_buf)
            if unit is None:
                break
            units.append(unit)
            self._stdin_buf = self._stdin_buf[len(unit):]
        # Timed from its first byte: more input must not extend the wait.
        if self._stdin_buf and (units or not waiting):
            self._stdin_since = time.time()
        for unit in units:
            result = self._unit(unit, rects)
            if result is not None:
                return result
        return None

    def _input_overdue(self):
        """The start of a sequence has waited too long for its rest. One
        or two bytes are most likely a key (Esc, Alt+]); a longer piece is
        a sequence split on a slow link and gets more time."""
        if not self._stdin_buf:
            return False
        limit = 0.05 if self._stdin_buf[:1] == b"\x1b" and \
            len(self._stdin_buf) <= 2 else 0.5
        return time.time() - self._stdin_since > limit

    @staticmethod
    def _parse_unit(buf):
        """One key unit: a byte, or a whole escape sequence. None: the rest
        is still to come. Alt+[ and Alt+] send the same two bytes a
        sequence starts with, so what can't continue one ends the wait:
        otherwise every later key would be held back."""
        if not buf:
            return None
        if buf[0:1] != b"\x1b":
            lead = buf[0]
            if lead < 0x80:
                return buf[:1]
            size = 4 if lead >= 0xF0 else 3 if lead >= 0xE0 \
                else 2 if lead >= 0xC0 else 1
            return buf[:size] if len(buf) >= size else None
        if len(buf) == 1:
            return None
        if buf[1:2] == b"[":
            for i in range(2, len(buf)):
                if 0x40 <= buf[i] <= 0x7E:
                    return buf[:i + 1]
                if not 0x20 <= buf[i] <= 0x3F:
                    return buf[:2]
            return None
        if buf[1:2] == b"O":
            return buf[:3] if len(buf) >= 3 else None
        if buf[1:2] == b"]":
            if len(buf) > 2 and not 0x30 <= buf[2] <= 0x39:
                return buf[:2]  # a reply starts with its number
            for i in range(3, len(buf)):
                if buf[i] == 0x07:
                    return buf[:i + 1]
                if buf[i] == 0x1b and buf[i + 1:i + 2] in (b"", b"\\"):
                    return buf[:i + 2] if len(buf) > i + 1 else None
                if buf[i] < 0x20:
                    return buf[:2]
            return None
        return buf[:2]

    def _restore_ime(self):
        saved, self._ime_saved = self._ime_saved, None
        imswitch.restore(saved)

    def _unit(self, unit, rects):
        result = self._unit_inner(unit, rects)
        # A Korean IME would hold the command key in its composition
        # buffer, so prefix mode (and panels opened from it) runs in ABC.
        if self._ime_saved and not (
                self._prefix_pending or self.reverse_open
                or self.form is not None or self.sidebar_focus
                or (self.explorer_open and self.explorer_focus)):
            self._restore_ime()
        return result

    def _unit_inner(self, unit, rects):
        if self.form is not None:
            self._focus_dirty = True
            return self._form_key(unit)
        if self.menu is not None:
            return self._menu_key(unit)
        if self._select is not None and not MOUSE_RE.match(unit):
            self._select = None
            self._focus_dirty = True
        if self._swap_from is not None and not MOUSE_RE.match(unit):
            self._end_swap()
            self._focus_dirty = True
            if unit == b"\x1b":
                return None
        if self.help_open and not self._prefix_pending:
            mouse = MOUSE_RE.match(unit)
            if mouse and (mouse.group(4) == b"m"
                          or int(mouse.group(1)) & 32):
                return None  # releases / motion don't dismiss
            self.help_open = False
            self._focus_dirty = True
            return None
        if self._prefix_pending:
            self._prefix_pending = False
            return self._prefix_unit(unit, rects)
        if self._repeat_until:
            if time.time() < self._repeat_until and ARROW_RE.match(unit):
                return self._prefix_unit(unit, rects)
            self._repeat_until = 0.0
        if unit == PREFIX:
            self._prefix_pending = True
            if self._ime_saved is None:  # the command key comes in ABC
                self._ime_saved = imswitch.to_latin()
            return None
        mouse = MOUSE_RE.match(unit)
        if mouse:
            self._mouse(unit, mouse, rects)
            result, self._explorer_result = self._explorer_result, None
            return result
        if self.reverse_open:
            return self._reverse_key(unit)
        if self.explorer_open and self.explorer_focus:
            return self._explorer_key(unit)
        if self.sidebar_focus:
            return self._sidebar_key(unit)
        active = self._active()
        if unit == b"\x16" and self._start_image_paste(active):
            return None
        if active is not None and active.conn is not None:
            active.view_offset = 0
            try:
                active.conn.send("D", unit)
            except socket.error:
                return AttachResult("detach")
        return None

    # -- clipboard image paste (Ctrl-V) -----------------------------------------
    def _start_image_paste(self, runtime):
        if runtime is None or not self.image_target:
            return False
        uploader = self.image_target(runtime.pane.get("meta") or {},
                                     runtime.window.get("meta") or {})
        if uploader is None:
            return False
        if self._paste_busy:
            self._flash("이미지 붙여넣기 진행 중…")
            return True
        self._paste_busy = True

        def work():
            try:
                data = clipimage.read_png()
                if data is None:  # no image: an ordinary Ctrl-V
                    self._paste_done(runtime, b"\x16", None)
                    return
                self._flash("클립보드 이미지 올리는 중… (%d KB)"
                            % (len(data) // 1024 + 1), 60)
                path = uploader(data)
                self._paste_done(runtime,
                                 clipimage.pasted_path(path).encode(),
                                 "이미지 첨부: " + path)
            except Exception as error:
                self._paste_done(runtime, None,
                                 "이미지 붙여넣기 실패: %s" % error)

        threading.Thread(target=work, daemon=True).start()
        return True

    @staticmethod
    def _clipboard_mode():
        """"pbcopy" when crow runs on the Mac whose clipboard is wanted,
        else "osc52": the outer terminal sets its own (local) clipboard,
        which is the only way through ssh. CROWCLI_CLIPBOARD overrides."""
        forced = os.environ.get("CROWCLI_CLIPBOARD")
        if forced in ("pbcopy", "osc52", "off"):
            return forced
        remote = os.environ.get("SSH_TTY") or os.environ.get("SSH_CONNECTION")
        if sys.platform == "darwin" and not remote and shutil.which("pbcopy"):
            return "pbcopy"
        return "osc52"

    def _set_clipboard(self, out, data):
        """A pane app asked to copy `data` (OSC 52): put it on the
        clipboard of the person at the keyboard."""
        mode = self._clipboard_mode()
        if mode == "off" or not data:
            return
        if mode == "pbcopy":
            def run():
                try:
                    subprocess.run(["pbcopy"], input=data, timeout=5,
                                   stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
                except (OSError, subprocess.SubprocessError):
                    pass
            threading.Thread(target=run, daemon=True).start()
        elif out is not None:
            out.write(b"\x1b]52;c;" + base64.b64encode(data) + b"\x07")
            out.flush()
        chars = len(data.decode("utf-8", "replace"))
        self._flash("클립보드에 복사됨 (%d자)" % chars, seconds=2)

    def _flash(self, text, seconds=4):
        self._paste_msg = (text, time.time() + seconds)
        self._probe_dirty = True

    def _paste_done(self, runtime, data, message):
        with self._paste_lock:
            self._paste_queue.append((runtime, data, message))

    def _flush_pastes(self):
        with self._paste_lock:
            done, self._paste_queue = self._paste_queue, []
        for runtime, data, message in done:
            self._paste_busy = False
            if message:
                self._flash(message)
            if data and runtime in self.runtimes and runtime.conn:
                runtime.view_offset = 0
                try:
                    runtime.conn.send("D", data)
                except socket.error:
                    pass

    _drag = None  # (node, split, strip, origin, span) while resizing

    # -- text selection in panes whose app doesn't use the mouse ---------
    # Positions are (line, col): line counts from the first line ever
    # scrolled off, so a selection holds still while the pane scrolls.
    _select = None  # {"pane", "anchor", "end", "active", "moved"}
    _last_press = (0.0, None, 0)  # time, (pane, line, col), click count
    _out = None  # the attach output, for OSC 52 copies
    WORD_STOP = set(" \t()[]{}<>\"'`,;|")

    @staticmethod
    def _view_start(runtime):
        screen = runtime.screen
        back = len(screen.scrollback)
        total = back + len(screen.grid)
        return (screen.pushed - back) + max(
            0, total - min(runtime.view_offset, back) - screen.rows)

    def _cell_at(self, runtime, rect, gx, gy):
        x, y, w, h = rect
        col = min(max(gx - x - 1, 0), w - 1)
        row = min(max(gy - y - 1, 0), h - 1)
        return (self._view_start(runtime) + row, col)

    @staticmethod
    def _line_at(runtime, line):
        screen = runtime.screen
        index = line - (screen.pushed - len(screen.scrollback))
        if 0 <= index < len(screen.scrollback):
            return screen.scrollback[index]
        index -= len(screen.scrollback)
        if 0 <= index < len(screen.grid):
            return screen.grid[index]
        return None

    def _selection_bounds(self):
        sel = self._select
        if not sel:
            return None
        return tuple(sorted((sel["anchor"], sel["end"])))

    def _selected_spans(self, runtime):
        """{view row: (first col, last col)} of the selection in a pane."""
        sel = self._select
        if not sel or sel["pane"] != runtime.id or \
                not (sel["moved"] or sel.get("unit")):
            return None
        (l0, c0), (l1, c1) = self._selection_bounds()
        start, spans = self._view_start(runtime), {}
        for row in range(runtime.screen.rows):
            line = start + row
            if l0 <= line <= l1:
                spans[row] = (c0 if line == l0 else 0,
                              c1 if line == l1 else 10 ** 6)
        return spans

    def _selection_text(self, runtime):
        (l0, c0), (l1, c1) = self._selection_bounds()
        out = []
        for line in range(l0, l1 + 1):
            cells = self._line_at(runtime, line) or []
            first = c0 if line == l0 else 0
            last = c1 if line == l1 else len(cells) - 1
            out.append("".join(cell[0] for cell in cells[first:last + 1])
                       .rstrip())
        return "\n".join(out)

    def _expand_unit(self, runtime, line, col, count):
        """Double click: the word under the cell; triple: the line."""
        cells = self._line_at(runtime, line) or []
        if count >= 3:
            text = "".join(c[0] for c in cells).rstrip()
            return (line, 0), (line, max(0, len(text) - 1))
        chars = []
        for cell in cells:  # a wide char's right half joins its left
            chars.append(cell[0] if cell[0] else
                         (chars[-1] if chars else " "))
        if not chars or col >= len(chars):
            return (line, col), (line, col)
        stop = chars[col] in self.WORD_STOP
        left = right = col
        while left > 0 and (chars[left - 1] in self.WORD_STOP) == stop:
            left -= 1
        while right < len(chars) - 1 and \
                (chars[right + 1] in self.WORD_STOP) == stop:
            right += 1
        return (line, left), (line, right)

    def _select_press(self, runtime, rect, gx, gy):
        cell = self._cell_at(runtime, rect, gx, gy)
        now = time.time()
        last_time, last_cell, count = self._last_press
        same = last_cell == (runtime.id,) + cell and now - last_time < 0.4
        count = count + 1 if same else 1
        self._last_press = (now, (runtime.id,) + cell, count)
        self._select = {"pane": runtime.id, "anchor": cell, "end": cell,
                        "active": True, "moved": False}
        if count >= 2:
            start, end = self._expand_unit(runtime, cell[0], cell[1],
                                           count)
            self._select.update(anchor=start, end=end, unit=True)
        self._focus_dirty = True

    def _select_drag(self, button, gx, gy, final, rects):
        sel = self._select
        runtime = self._runtime(sel["pane"])
        rect = rects.get(sel["pane"])
        if runtime is None or rect is None:
            self._select = None
            return
        if button & 64:
            return  # the wheel mid-drag
        if final == b"m" or not button & 32:  # released (or a new press)
            sel["active"] = False
            if sel["moved"] or sel.get("unit"):
                text = self._selection_text(runtime)
                if text.strip():
                    self._set_clipboard(self._out, text.encode())
            else:
                self._select = None  # a plain click selects nothing
            self._focus_dirty = True
            return
        x, y, w, h = rect
        back = len(runtime.screen.scrollback)
        # At (or past) the top / bottom row the view scrolls, like tmux:
        # a terminal never reports a row above the first.
        if gy - 1 <= y and runtime.view_offset < back:
            runtime.view_offset += 1
        elif gy - 1 >= y + h - 1 and runtime.view_offset > 0:
            runtime.view_offset -= 1
        end = self._cell_at(runtime, rect, gx, gy)
        if end != sel["end"] or not sel["moved"]:
            sel["end"] = end
            sel["moved"] = sel["moved"] or end != sel["anchor"]
            self._focus_dirty = True
    _swap_from = None  # pane waiting for the click that picks its partner

    def _start_swap(self, pane_id):
        self._swap_from = pane_id
        self._flash("자리를 바꿀 pane을 클릭하세요 · Esc 취소", seconds=30)
        self._focus_dirty = True

    def _end_swap(self):
        self._swap_from = None
        self._paste_msg = None
        self._probe_dirty = True

    def _swap_panes(self, a, b):
        """Exchange two panes' places in the layout (sizes stay with the
        places) and persist it."""
        if a == b or self._window is None:
            return False

        def walk(tree):
            if not tree:
                return
            if "leaf" in tree:
                if tree["leaf"] == a:
                    tree["leaf"] = b
                elif tree["leaf"] == b:
                    tree["leaf"] = a
                return
            walk(tree.get("a"))
            walk(tree.get("b"))
        walk(self._window.get("layout"))
        self._focus_dirty = True
        if self.layout_saver:
            try:
                self.layout_saver(self._window["id"],
                                  self._window.get("layout"))
            except Exception:
                pass
        return True

    def _flip_split(self, pane_id=None):
        """C-b Space: the split a pane sits in turns from side by side to
        one above the other, or back. Same panes, same ratio."""
        if self._window is None or self._window.get("zoomed"):
            return False
        pane_id = pane_id or self.active_id

        def parent(tree):
            if not tree or "leaf" in tree:
                return None
            for side in ("a", "b"):
                child = tree.get(side) or {}
                if child.get("leaf") == pane_id:
                    return tree
                found = parent(child)
                if found is not None:
                    return found
            return None
        node = parent(self._window.get("layout"))
        if node is None:
            self._flash("분할된 pane이 아니에요")
            return False
        node["split"] = "h" if node.get("split") == "v" else "v"
        self._focus_dirty = True  # the loop re-lays out and resizes PTYs
        if self.layout_saver:
            try:
                self.layout_saver(self._window["id"],
                                  self._window.get("layout"))
            except Exception:
                pass
        return True

    def _swap_step(self, step):
        """C-b { / }: swap the active pane with the previous / next one."""
        if self._window is None or self._window.get("zoomed"):
            return
        order = registry_mod.layout_pane_ids(self._window.get("layout"))
        if len(order) < 2 or self.active_id not in order:
            return
        other = order[(order.index(self.active_id) + step) % len(order)]
        self._swap_panes(self.active_id, other)

    def _divider_at(self, gx, gy):
        if self._window is None or self._window.get("zoomed"):
            return None
        col, row = gx - 1, gy - 1
        for found in split_dividers(self._window.get("layout"),
                                    *self._area()):
            x, y, w, h = found[2]
            if x <= col < x + w and y <= row < y + h:
                return found
        return None

    def _drag_divider(self, button, gx, gy, final):
        node, split, _strip, origin, span = self._drag
        if final == b"m" or not button & 32:  # released (or a new press)
            self._drag = None
            if self.layout_saver and self._window is not None:
                try:
                    self.layout_saver(self._window["id"],
                                      self._window.get("layout"))
                except Exception:
                    pass
            return
        ratio = drag_ratio((gx if split == "v" else gy) - 1, origin, span)
        if ratio != node.get("ratio"):
            node["ratio"] = ratio
            self._focus_dirty = True  # loop re-lays out and resizes PTYs

    def _mouse(self, unit, match, rects):
        button, gx, gy = int(match.group(1)), int(match.group(2)), \
            int(match.group(3))
        final = match.group(4)
        if self._drag is not None:
            self._drag_divider(button, gx, gy, final)
            return
        if self._select is not None and self._select["active"]:
            self._select_drag(button, gx, gy, final, rects)
            return
        if self._select is not None and final == b"M" and \
                not button & 64:
            self._select = None  # any new click drops the old highlight
            self._focus_dirty = True
        if self._swap_from is not None:
            if final != b"M" or button & 96:
                return  # releases, drags and the wheel
            source = self._swap_from
            self._end_swap()
            for pane_id, (x, y, w, h) in rects.items():
                if x < gx <= x + w and y < gy <= y + h:
                    if self._swap_panes(source, pane_id):
                        self._focus(source)  # focus stays on the mover
                    break
            self._focus_dirty = True
            return
        _, rows = self._winsize()
        if gy <= self.TOP or gy >= rows:  # the bar / the closing rule
            hits = self._bar_buttons + self._tab_buttons if gy <= self.TOP \
                else self._foot_buttons
            if final == b"M" and button & ~24 == 2:
                for x0, x1, action in hits:
                    if x0 <= gx < x1 and action[0] == "window":
                        self._window_menu(action[1], gx, gy)
                return
            if final == b"M":
                for x0, x1, action in hits:
                    if not x0 <= gx < x1:
                        continue
                    if action == "explorer":
                        self._toggle_explorer()
                    elif action == "sidebar":
                        self._toggle_sidebar()
                    elif action == "new-window":
                        self._explorer_result = AttachResult("new")
                    elif action == "detach":
                        self._explorer_result = AttachResult("detach")
                    elif action == "help":
                        self.help_open = True
                        self._help_opened_at = time.time()
                        self._help_full = False
                        self._focus_dirty = True
                    elif action[0] == "window":
                        self._explorer_result = AttachResult(
                            "switch", ("index", action[1]))
            return
        pane_x = self._area()[0]
        if self.explorer_open and gx <= pane_x:
            if final == b"M" and not self.explorer_focus:
                self.explorer_focus = True
                self._focus_dirty = True
            self._explorer_click(button, gx, gy, final)
            return
        if gx <= pane_x:
            if final == b"M" and button & ~24 == 2:
                self._sidebar_menu(gx, gy)
                self._focus_dirty = True
                return
            if final == b"M" and button not in (64, 65):
                result = self._sidebar_click(gy, gx)
                if result is not None:
                    self._explorer_result = result
                else:
                    self._focus_dirty = True
            return
        if self.reverse_open:
            self._reverse_click(button, gx, gy, final)
            return
        if self.explorer_open and self.explorer_focus and final == b"M" \
                and button not in (64, 65):
            self.explorer_focus = False  # keys go to the clicked pane
            self._focus_dirty = True
        if self.sidebar_focus and final == b"M" and button not in (64, 65):
            self._leave_sidebar()
        if final == b"M" and button == 0:
            divider = self._divider_at(gx, gy)
            if divider is not None:  # grab a split border to resize
                self._drag = divider
                return
        for pane_id, (x, y, w, h) in rects.items():
            if not (x < gx <= x + w and y < gy <= y + h):
                continue
            runtime = self._runtime(pane_id)
            if runtime is None:
                return
            if final == b"M" and button & ~24 == 2:
                # Right-click: the pane menu (Shift+right-click still
                # reaches an app that uses the mouse).
                self._focus(pane_id)
                self._focus_dirty = True
                self._pane_menu(pane_id, gx, gy)
                return
            if final == b"M" and button == 0 and \
                    not runtime.screen.mouse_mode:
                choice = self._prompt_choice(runtime, gx - x - 1, gy - y - 1)
                if choice is not None:  # a clickable crow prompt option
                    self._focus(pane_id)
                    self._focus_dirty = True
                    runtime.view_offset = 0
                    try:
                        runtime.conn.send("D", choice)
                    except (socket.error, AttributeError):
                        pass
                    return
            if button in (64, 65):  # wheel
                if runtime.screen.mouse_mode:
                    self._forward_mouse(runtime, button, gx - x, gy - y,
                                        final)
                else:
                    limit = len(runtime.screen.scrollback)
                    if button == 64:
                        runtime.view_offset = min(limit,
                                                  runtime.view_offset + 3)
                    else:
                        runtime.view_offset = max(
                            0, runtime.view_offset - 3)
                    self._focus(pane_id)
                    self._focus_dirty = True
                return
            if final == b"M":
                self._focus_dirty = self._focus(pane_id) or \
                    self._focus_dirty
            if runtime.screen.mouse_mode:
                self._forward_mouse(runtime, button, gx - x, gy - y, final)
            elif final == b"M" and button == 0:
                self._select_press(runtime, (x, y, w, h), gx, gy)
            return

    # Prompts crow itself prints inside a pane, with clickable options:
    # (marker on the clicked row or the one above, [(label, input)]).
    CLICK_PROMPTS = (
        ("[crow-cli] ssh 연결이 끊겼습니다",
         (("Enter: 다시 접속", b"\r"), ("q: 연결 끊기", b"q\r"),
          ("s: 로컬 셸", b"s\r"))),
    )

    def _prompt_choice(self, runtime, col, row):
        """Input for a crow prompt option at a pane cell (0-based)."""
        lines = runtime.screen.lines_for_view(runtime.view_offset)

        def text_of(index):
            chars, cols = [], []
            for x, cell in enumerate(lines[index]):
                if cell[0]:  # "" = right half of a wide character
                    chars.append(cell[0])
                    cols.append(x)
            return "".join(chars), cols
        if not 0 <= row < len(lines):
            return None
        text, cols = text_of(row)
        near = text + (text_of(row - 1)[0] if row else "")
        for marker, options in self.CLICK_PROMPTS:
            if marker not in near:
                continue
            for label, data in options:
                at = text.find(label)
                if at < 0:
                    continue
                last = at + len(label) - 1
                if cols[at] <= col < cols[last] + char_width(text[last]):
                    return data
        return None

    def _forward_mouse(self, runtime, button, lx, ly, final):
        try:
            runtime.conn.send("D", ("\x1b[<%d;%d;%d" % (button, lx, ly))
                              .encode() + final)
        except socket.error:
            pass

    # -- reverse agent panel --------------------------------------------------
    def _toggle_reverse(self):
        self.explorer_open = False
        if self.reverse_open:
            self.reverse_open = False
        else:
            if self.reverse_data_provider:
                try:
                    self.reverse_data = self.reverse_data_provider() \
                        or {"hosts": [], "sessions": []}
                except Exception:
                    self.reverse_data = {"hosts": [], "sessions": []}
            self.reverse_stage = "provider"
            self.reverse_sel = 0
            self.reverse_scroll = 0
            if not self._pending_host and not self._pending_local:
                hosts = self.reverse_data.get("hosts", [])
                if hosts:  # most recently used first (cli sorts)
                    self._pending_host = hosts[0]
            self.reverse_open = True
        self._focus_dirty = True

    def _reverse_targets(self):
        return [("host", host)
                for host in self.reverse_data.get("hosts", [])]

    def _cycle_target(self):
        targets = self._reverse_targets()
        if not targets:
            return
        current = ("local", None) if self._pending_local else \
            ("host", self._pending_host)
        index = next((i for i, t in enumerate(targets)
                      if t[0] == current[0]
                      and (t[0] == "local" or t[1] is current[1]
                           or (t[1] or {}).get("name")
                           == (current[1] or {}).get("name"))), -1)
        kind, host = targets[(index + 1) % len(targets)]
        self._pending_local = kind == "local"
        self._pending_host = host
        self.reverse_sel = 0

    KEY_STAGES = ("keys", "key", "key-delete")

    def _key_rows(self):
        key = self._pending_key or {}
        if self.reverse_stage == "keys":
            rows = [{"kind": "key-generate",
                     "label": "+ 새 키 만들기 (Ed25519)"}]
            for managed, heading in ((True, "관리 키"),
                                     (False, "이 컴퓨터 · ~/.ssh")):
                group = [k for k in self.key_list
                         if bool(k.get("managed")) == managed]
                if not group:
                    continue
                rows.append({"kind": "info", "label": ""})
                rows.append({"kind": "info", "label": heading})
                for item in group:
                    fingerprint = item.get("sha256", "")
                    rows.append({"kind": "key-open", "key": item, "label":
                                 "◆ %s · %s %s" % (
                                     item["name"], item.get("type", "?"),
                                     fingerprint[7:15] + "…"
                                     if fingerprint else "")})
            return rows
        if self.reverse_stage == "key":
            rows = [{"kind": "key-copy", "label": "공개키 클립보드에 복사"}]
            if key.get("managed"):
                rows += [{"kind": "key-rename", "label": "이름 변경…"},
                         {"kind": "key-remove", "label": "삭제…"}]
            rows += [{"kind": "info", "label": ""},
                     {"kind": "info", "label": "종류  %s · %s" % (
                         key.get("type", "?"), key.get("origin", ""))},
                     {"kind": "info", "label": "지문  " +
                      key.get("sha256", "?")},
                     {"kind": "info", "label": "경로  " + key.get(
                         "path", "").replace(os.path.expanduser("~"), "~", 1)},
                     {"kind": "info", "label": "사용  " + (
                         ", ".join(key.get("hosts") or []) or "없음")}]
            return rows
        rows = [{"kind": "key-unregister",
                 "label": "등록만 해제 (파일은 그대로)"}]
        if not key.get("imported"):
            rows.append({"kind": "key-delete-files",
                         "label": "개인키·공개키 파일까지 삭제"})
        rows.append({"kind": "key-back", "label": "취소"})
        return rows

    def _key_activate(self, row):
        kind, key = row["kind"], self._pending_key
        if kind == "key-open":
            self._pending_key = row["key"]
            self.reverse_stage = "key"
        elif kind == "key-generate":
            self.reverse_open = False
            return AttachResult("key-generate", None)
        elif kind == "key-copy" and "copy" in self.key_actions:
            self._flash(self.key_actions["copy"](key))
        elif kind == "key-rename":
            self.reverse_open = False
            return AttachResult("key-rename", key)
        elif kind == "key-remove":
            self.reverse_stage = "key-delete"
        elif kind in ("key-unregister", "key-delete-files") \
                and "delete" in self.key_actions:
            self._flash(self.key_actions["delete"](
                key, kind == "key-delete-files"))
            self._load_keys()
            self._pending_key = None
            self.reverse_stage = "keys"
        elif kind == "key-back":
            self.reverse_stage = "key"
        else:
            return None
        self.reverse_sel = 0
        self.reverse_scroll = 0
        return None

    def _key_back(self):
        if self.reverse_stage == "key-delete":
            self.reverse_stage = "key"
        elif self.reverse_stage == "key":
            self.reverse_stage = "keys"
            self._pending_key = None
        else:
            self.reverse_open = False
        self.reverse_sel = 0
        self.reverse_scroll = 0

    def _history_rows(self):
        history = self._history or {}
        rows = [{"kind": "info", "label": "폴더  " + self._short_path(
            history.get("root", ""), 30)}]
        if history.get("error"):
            return rows + [{"kind": "info",
                            "label": "✗ " + history["error"]}]
        items = history.get("items")
        if items is None:
            return rows + [{"kind": "info", "label": "불러오는 중…"}]
        if not items:
            return rows + [{"kind": "info",
                            "label": "이 폴더의 지난 대화가 없어요"}]
        return rows + [{"kind": "history-pick", "id": item["id"],
                        "label": "%s · %s" % (self._ago(item["updated"]),
                                              item["title"])}
                       for item in items]

    @staticmethod
    def _ago(stamp):
        seconds = max(0, time.time() - (stamp or 0))
        if seconds < 60:
            return "방금"
        if seconds < 3600:
            return "%d분 전" % (seconds // 60)
        if seconds < 86400:
            return "%d시간 전" % (seconds // 3600)
        return "%d일 전" % (seconds // 86400)

    def _open_history(self, provider):
        """List this folder's earlier conversations in the background (a
        server round trip) and show them as resumable rows."""
        root = self._active_cwd()
        history = {"provider": provider, "root": root, "items": None,
                   "error": None}
        self._history = history
        self.reverse_stage = "history"
        self.reverse_sel = 1
        host, local = self._pending_host, self._pending_local

        def fetch():
            try:
                history["items"] = list(self.history_provider(
                    provider, root, host_ref=host, local=local))
            except Exception as error:  # shown in the panel
                history["error"] = str(error) or error.__class__.__name__
            self._probe_dirty = True  # repaint from the attach loop
        threading.Thread(target=fetch, daemon=True).start()

    def _reverse_rows(self):
        if self.reverse_stage in self.KEY_STAGES:
            return self._key_rows()
        if self.reverse_stage == "history":
            return self._history_rows()
        if self.reverse_stage == "menu" and self._pending_host:
            host = self._pending_host
            state = self._host_status.get(
                host.get("address") or host.get("name") or "", {})                 .get("state", "")
            suffix = " · " + state if state else ""
            connected = bool(host.get("ssh_session"))
            ssh_rows = [
                {"kind": "ssh", "label": "SSH 세션으로 이동"},
                {"kind": "disconnect", "label": "SSH 연결 끊기 (세션 닫기)"},
            ] if connected else [
                {"kind": "ssh", "label": "SSH 접속 (터미널 열기)"}]
            return ssh_rows + [
                {"kind": "reverse-open",
                 "label": "리버스 에이전트 실행 →"},
                {"kind": "check", "label": "키·연결 확인" + suffix},
                {"kind": "info", "label": ""},
                {"kind": "host-edit", "label": "호스트 수정…"},
                {"kind": "host-delete", "label": "호스트 삭제…"},
            ]
        if self.reverse_stage == "host-delete" and self._pending_host:
            return [{"kind": "host-delete-yes",
                     "label": "삭제 (열린 세션은 그대로)"},
                    {"kind": "host-delete-no", "label": "취소"}]
        if not self._pending_host and not self._pending_local:
            return [{"kind": "none",
                     "label": "저장된 호스트가 없습니다"}]
        if self._pending_local:
            target = "대상: 로컬 샌드박스"
        else:
            host = self._pending_host or {}
            target = "대상: %s — %s" % (host.get("name", "?"),
                                        host.get("address", ""))
            cached = self._host_status.get(
                host.get("address") or host.get("name") or "", {})
            if str(cached.get("state", "")).startswith("연결 실패"):
                target += " · ✗ " + cached["state"]
        rows = [{"kind": "target", "label": target + "  (Tab 변경)"}]
        providers = ["fake"] if self._pending_local else \
            ["claude", "codex", "grok", "agy"]
        for provider in providers:
            rows.append({"kind": "provider",
                         "label": provider + " 실행",
                         "provider": provider})
        if self.history_provider and not self._pending_local:
            rows.append({"kind": "info", "label": ""})
            for provider in ("claude", "codex"):
                rows.append({"kind": "history-open", "provider": provider,
                             "label": "↺ %s 이전 대화 이어가기…" % provider})
        return rows

    def _active_cwd(self):
        root = None
        if self.explorer_root_provider:
            try:
                root = self.explorer_root_provider(self.active_id)
            except Exception:
                root = None
        if not root:
            active = self._active()
            root = (active.pane.get("cwd") if active else None) \
                or os.getcwd()
        return root

    def _reverse_activate(self):
        rows = self._reverse_rows()
        if not rows or self.reverse_sel >= len(rows):
            return None
        row = rows[self.reverse_sel]
        if self.reverse_stage in self.KEY_STAGES:
            result = self._key_activate(row)
            self._focus_dirty = True
            return result
        if row["kind"] in ("none", "info"):
            pass
        elif row["kind"] == "host-edit":
            self._open_host_form(self._pending_host)
        elif row["kind"] == "host-delete":
            self.reverse_stage = "host-delete"
            self.reverse_sel = 0
        elif row["kind"] == "host-delete-no":
            self.reverse_stage = "menu"
            self.reverse_sel = 0
        elif row["kind"] == "host-delete-yes":
            if self.host_form and "delete" in self.host_form:
                self._flash(self.host_form["delete"](self._pending_host))
            self._pending_host = None
            self.reverse_open = False
            self._sidebar_at = 0.0
        elif row["kind"] == "ssh":
            self.reverse_open = False
            return AttachResult("ssh-connect", self._pending_host)
        elif row["kind"] == "disconnect":
            self.reverse_open = False
            self._sidebar_at = 0.0
            return AttachResult("host-disconnect", self._pending_host)
        elif row["kind"] == "reverse-open":
            self.reverse_stage = "provider"
            self.reverse_sel = 0
        elif row["kind"] == "check":
            self.reverse_open = False
            return AttachResult("host-check", self._pending_host)
        elif row["kind"] == "target":
            self._cycle_target()
        elif row["kind"] == "provider":
            root = self._active_cwd()
            self.reverse_open = False
            return AttachResult("reverse-start", {
                "local": self._pending_local, "host": self._pending_host,
                "provider": row["provider"], "client_root": root})
        elif row["kind"] == "history-open":
            self._open_history(row["provider"])
        elif row["kind"] == "history-pick":
            history = self._history
            self.reverse_open = False
            return AttachResult("reverse-start", {
                "local": self._pending_local, "host": self._pending_host,
                "provider": history["provider"],
                "client_root": history["root"], "session_id": row["id"]})
        self._focus_dirty = True
        return None

    def _reverse_key(self, unit):
        if unit.startswith(b"\x1b"):
            final = unit[-1:]
            rows = self._reverse_rows()
            if final == b"A":
                self.reverse_sel = max(0, self.reverse_sel - 1)
            elif final == b"B":
                self.reverse_sel = min(max(0, len(rows) - 1),
                                       self.reverse_sel + 1)
            self._focus_dirty = True
            return None
        key = latin_key(unit.decode(errors="ignore"))
        if key in ("q", "\x1b"):
            self._reverse_back()
        elif key == "\t":
            if self.reverse_stage not in self.KEY_STAGES:
                self._cycle_target()
        elif key in ("\r", "\n"):
            return self._reverse_activate()
        elif key == "j":
            self.reverse_sel = min(
                max(0, len(self._reverse_rows()) - 1),
                self.reverse_sel + 1)
        elif key == "k":
            self.reverse_sel = max(0, self.reverse_sel - 1)
        self._focus_dirty = True
        return None

    _reverse_back_hit = (0, 0)

    def _reverse_can_go_back(self):
        stage = self.reverse_stage
        return stage in ("key", "key-delete", "host-delete",
                         "history") \
            or (stage == "provider" and bool(self._pending_host))

    def _reverse_back_label(self):
        return " ‹ 뒤로 " if self._reverse_can_go_back() else " ✕ 닫기 "

    def _reverse_back(self):
        """One stage back (q / Esc / the title's ‹ 뒤로), else close."""
        if self.reverse_stage in self.KEY_STAGES:
            self._key_back()
        elif self.reverse_stage == "history":
            self.reverse_stage = "provider"
            self.reverse_sel = 0
        elif self.reverse_stage == "host-delete" or \
                (self.reverse_stage == "provider" and self._pending_host):
            self.reverse_stage = "menu"  # back to the host menu
            self.reverse_sel = 0
        else:
            self.reverse_open = False
        self._focus_dirty = True

    def _reverse_click(self, button, gx, gy, final):
        _x, _y, area_w, area_h = self._area()
        gy -= self.TOP  # panel-relative row
        width = min(40, area_w)
        if button in (64, 65):
            self.reverse_sel = max(0, min(
                max(0, len(self._reverse_rows()) - 1),
                self.reverse_sel + (3 if button == 65 else -3)))
            self._focus_dirty = True
            return
        if final != b"M":
            return
        if gx - self._area()[0] > width or gy > area_h:
            self.reverse_open = False
            self._focus_dirty = True
            return
        x0, x1 = self._reverse_back_hit
        if gy == 1 and x0 <= gx < x1:
            self._reverse_back()
            return
        row = gy - 3  # title + subtitle rows
        if row < 0:
            return
        index = self.reverse_scroll + row
        if index >= len(self._reverse_rows()):
            return
        self.reverse_sel = index  # one click runs it, like the sidebar
        self._focus_dirty = True
        result = self._reverse_activate()
        if result is not None:
            self._explorer_result = result

    def _overlay_shape(self):
        menu = self.menu
        return ((menu["x"], menu["y"], menu.get("title"),
                 len(menu["items"])) if menu is not None else None,
                bool(self.help_open),
                self.form.get("kind") if self.form is not None else None,
                self._reverse_visible() if self.reverse_open else 0,
                bool(self.explorer_open), bool(Client.sidebar_open))

    def _reverse_visible(self, rows=None):
        """Rows the panel lists: its content, capped by the screen."""
        area_h = self._area()[3]
        if rows is None:
            rows = self._reverse_rows()
        return max(1, min(len(rows), area_h - 3))

    def _reverse_chunk(self):
        _x, _y, area_w, area_h = self._area()
        width = min(40, area_w)
        inner = width - 2
        out = []
        col = self._area()[0] + 1
        bg = theme.besc(theme.TEXT)
        edge = bg + theme.besc(theme.LINE)
        keys = self.reverse_stage in self.KEY_STAGES
        title = " SSH 키 " if keys else " 호스트 " \
            if self.reverse_stage in ("menu", "host-delete") \
            else " 이전 대화 " if self.reverse_stage == "history" \
            else " 리버스 에이전트 "
        back = self._reverse_back_label()
        fill = max(0, inner - self._width(title) - self._width(back))
        top = self.TOP
        out.append(("\x1b[%d;%dH" % (top + 1, col)).encode() + edge
                   + "╭".encode()
                   + bg + theme.besc(theme.ACCENT_BOLD) + title.encode() + edge
                   + ("─" * fill).encode() + bg + theme.besc(theme.ACCENT)
                   + back.encode() + edge + "╮".encode() + b"\x1b[0m")
        self._reverse_back_hit = (col + 1 + inner - self._width(back),
                                  col + 1 + inner)
        key_name = (self._pending_key or {}).get("name", "")
        if self.reverse_stage == "keys":
            subtitle = " 관리 키 + ~/.ssh 자동 발견"
        elif self.reverse_stage == "key":
            subtitle = " " + key_name
        elif self.reverse_stage == "key-delete":
            subtitle = " %s 삭제" % key_name
        elif self.reverse_stage == "host-delete" and self._pending_host:
            subtitle = " %s 호스트를 삭제할까요?" % \
                self._pending_host.get("name", "?")
        elif self.reverse_stage == "menu" and self._pending_host:
            subtitle = " %s — %s" % (self._pending_host.get("name", "?"),
                                      self._pending_host.get("address", ""))
        elif self.reverse_stage == "history" and self._history:
            subtitle = " %s · %s" % (
                self._history["provider"],
                (self._pending_host or {}).get("name", "호스트"))
        elif not self._pending_host and not self._pending_local:
            subtitle = " 왼쪽 목록 '호스트' 옆 +를 먼저 눌러주세요"
        else:
            target = "로컬 샌드박스" if self._pending_local else \
                (self._pending_host or {}).get("name", "호스트")
            subtitle = " %s에서 실행할 에이전트" % target
        out.append(("\x1b[%d;%dH" % (top + 2, col)).encode() + edge
                   + "│".encode()
                   + bg + theme.besc(theme.MUTED)
                   + self._pad(subtitle, inner).encode()
                   + edge + "│".encode() + b"\x1b[0m")
        rows = self._reverse_rows()
        visible = self._reverse_visible(rows)  # as tall as its rows
        if self.reverse_sel < self.reverse_scroll:
            self.reverse_scroll = self.reverse_sel
        if self.reverse_sel >= self.reverse_scroll + visible:
            self.reverse_scroll = self.reverse_sel - visible + 1
        for row in range(visible):
            index = self.reverse_scroll + row
            if index < len(rows):
                label = rows[index]["label"]
                selected = index == self.reverse_sel
            else:
                label, selected = "", False
            info = index < len(rows) and rows[index]["kind"] == "info"
            style = theme.besc(theme.SELECTED) if selected else \
                bg + (theme.besc(theme.MUTED) if info else theme.besc(theme.TEXT))
            prefix = "▸" if selected else " "
            out.append(("\x1b[%d;%dH" % (row + 3 + top, col)).encode() + edge
                       + "│".encode() + style
                       + self._pad(prefix + label, inner).encode()
                       + edge + "│".encode() + b"\x1b[0m")
        hint = " Enter 열기 · q 닫기 " if self.reverse_stage == "keys" \
            else " Enter 선택 · q 뒤로 " if keys \
            else " Enter 선택 · q 닫기 " \
            if self.reverse_stage in ("menu", "host-delete") \
            else " Enter 시작 · Tab 대상 변경 · q 닫기 "
        out.append(("\x1b[%d;%dH" % (visible + 3 + top, col)).encode()
                   + edge
                   + "╰".encode() + bg + theme.besc(theme.MUTED) + hint.encode()
                   + edge + ("─" * max(0, inner - self._width(hint))
                             + "╯").encode() + b"\x1b[0m")
        return b"".join(out)

    # -- file explorer ------------------------------------------------------
    def _toggle_explorer(self):
        self.reverse_open = False
        if self.explorer_open:
            self.explorer_open = False
        else:
            root = None
            if self.explorer_root_provider:
                try:
                    root = self.explorer_root_provider(self.active_id)
                except Exception:
                    root = None
            if not root:
                active = self._active()
                root = active.pane.get("cwd") if active else os.getcwd()
            self.explorer_path = os.path.realpath(
                os.path.expanduser(root))
            if not os.path.isdir(self.explorer_path):
                self.explorer_path = os.path.expanduser("~")
            self._explorer_load()
            self.explorer_open = True
            self.explorer_focus = True
        self._focus_dirty = True

    def _explorer_load(self):
        entries = []
        try:
            names = os.listdir(self.explorer_path)
        except OSError:
            names = []
        for name in sorted(names, key=lambda n: n.lower()):
            path = os.path.join(self.explorer_path, name)
            entries.append((name, os.path.isdir(path), path))
        entries.sort(key=lambda item: (not item[1], item[0].lower()))
        parent = os.path.dirname(self.explorer_path)
        if parent != self.explorer_path:
            entries.insert(0, ("..", True, parent))
        self.explorer_entries = entries
        self.explorer_sel = min(self.explorer_sel,
                                max(0, len(entries) - 1))
        self.explorer_scroll = 0

    def _explorer_open_entry(self):
        if not self.explorer_entries:
            return None
        _name, is_dir, path = self.explorer_entries[self.explorer_sel]
        if is_dir:
            self.explorer_path = path
            self.explorer_sel = 0
            self._explorer_load()
            self._focus_dirty = True
            return None
        self.explorer_open = False
        return AttachResult("open-file", path)

    def _explorer_key(self, unit):
        if unit.startswith(b"\x1b"):
            final = unit[-1:]
            if final == b"A":
                self.explorer_sel = max(0, self.explorer_sel - 1)
            elif final == b"B":
                self.explorer_sel = min(len(self.explorer_entries) - 1,
                                        self.explorer_sel + 1)
            elif final == b"C":
                return self._explorer_open_entry()
            elif final == b"D":
                parent = os.path.dirname(self.explorer_path)
                if parent != self.explorer_path:
                    self.explorer_path = parent
                    self.explorer_sel = 0
                    self._explorer_load()
            self._focus_dirty = True
            return None
        key = latin_key(unit.decode(errors="ignore"))
        if key in ("q", "\x1b"):
            self.explorer_open = False
        elif key in ("\r", "\n"):
            return self._explorer_open_entry()
        elif key == "j":
            self.explorer_sel = min(len(self.explorer_entries) - 1,
                                    self.explorer_sel + 1)
        elif key == "k":
            self.explorer_sel = max(0, self.explorer_sel - 1)
        elif key in ("\x7f", "h"):
            parent = os.path.dirname(self.explorer_path)
            if parent != self.explorer_path:
                self.explorer_path = parent
                self.explorer_sel = 0
                self._explorer_load()
        elif key == "r":
            self._explorer_load()
        self._focus_dirty = True
        return None

    def _explorer_click(self, button, gx, gy, final):
        area_h = self._area()[3]
        gy -= self.TOP  # panel-relative row
        if button in (64, 65):
            self.explorer_sel = max(0, min(
                len(self.explorer_entries) - 1,
                self.explorer_sel + (3 if button == 65 else -3)))
            self._focus_dirty = True
            return
        if final != b"M" or gy > area_h:
            return
        x0, x1 = self._explorer_refresh_hit
        if gy == 1 and x0 <= gx < x1:
            self._explorer_load()
            self._focus_dirty = True
            return
        row = gy - 2  # row 1 is the panel title
        if row < 0:
            return
        index = self.explorer_scroll + row
        if index >= len(self.explorer_entries):
            return
        now = time.time()
        last_time, last_index = self._last_click
        self.explorer_sel = index
        self._focus_dirty = True
        # Folders open on one click; files (which open an editor pane)
        # still take a double click.
        if self.explorer_entries[index][1] or \
                (last_index == index and now - last_time < 0.4):
            result = self._explorer_open_entry()
            if result is not None:
                self._explorer_result = result
        self._last_click = (now, index)

    _explorer_result = None
    _explorer_refresh_hit = (0, 0)

    HELP_ANIM = 0.14  # seconds for the pop-in

    def _help_animating(self):
        return self.help_open and not self._help_full

    def _help_lines(self, inner):
        """[(text, style)] rows inside the popup box."""
        key_w = max(self._width(k) for k, _ in HELP_KEYS) + 4
        col_w = key_w + max(self._width(d) for _, d in HELP_KEYS) + 2
        columns = 2 if inner >= col_w * 2 + 2 else 1
        per_col = -(-len(HELP_KEYS) // columns)
        rows = [("", None),
                ("  Ctrl-B 를 누른 다음:", theme.TEXT),
                ("  한글 입력 중이면 Ctrl을 누른 채로 (Ctrl-B Ctrl-D = detach)",
                 theme.MUTED)]
        rows.append(("", None))
        for i in range(per_col):
            parts = []
            for c in range(columns):
                index = c * per_col + i
                if index < len(HELP_KEYS):
                    key, desc = HELP_KEYS[index]
                    parts.append((self._pad("  " + key, key_w),
                                  self._pad(desc, col_w - key_w)))
            rows.append((parts, "keys"))
        rows.append(("", None))
        rows.append(("  마우스: pane 우클릭 = 분할·확대·닫기·이름 메뉴 · "
                     "경계선 드래그 = 크기 조절", theme.MUTED))
        rows.append(("  pane 드래그 = 글자 선택·복사 (더블클릭 단어 · 세 번 줄)",
                     theme.MUTED))
        rows.append(("  위 탭 클릭 = 윈도우 전환 · + = 새 윈도우 · "
                     "아래 detach / help 도 클릭", theme.MUTED))
        rows.append(("  왼쪽 목록: 세션·호스트 클릭 = 메뉴", theme.MUTED))
        rows.append(("  Ctrl-V: 클립보드 이미지를 원격 pane에 경로로 첨부",
                     theme.MUTED))
        rows.append(("  사이드바 SSH 키: 생성·공개키 복사·이름 변경·삭제",
                     theme.MUTED))
        return rows

    def _help_chunk(self):
        cols, rows = self._winsize()
        full_w = min(68, cols - 2)
        inner = full_w - 2
        lines = self._help_lines(inner)
        full_h = min(len(lines) + 3, rows - 1)
        elapsed = time.time() - self._help_opened_at
        t = min(1.0, max(0.0, elapsed / self.HELP_ANIM))
        grow = 1 - (1 - t) ** 3  # ease-out
        width = max(10, int(round(full_w * (0.6 + 0.4 * grow))))
        height = max(3, int(round(full_h * (0.6 + 0.4 * grow))))
        width, height = min(width, full_w), min(height, full_h)
        inner = width - 2
        left = max(0, (cols - width) // 2)
        top = max(0, (rows - 1 - height) // 2)
        box = theme.esc(theme.LINE)
        body = theme.esc(theme.TEXT)
        out = []

        def put(row, text):
            out.append("\x1b[%d;%dH" % (top + row + 1, left + 1) + text)

        title = " crow-cli 단축키 "
        put(0, self._titled_edge(box, title, inner, lead="─"))
        if t >= 1.0:
            visible = lines[:height - 3]
            self._help_full = True
        else:
            visible = [("", None)] * (height - 3)
        for i, (content, style) in enumerate(visible):
            if style == "keys":
                text = ""
                used = 0
                for key, desc in content:
                    text += (theme.esc(theme.ACCENT_BOLD) + key
                             + body + desc)
                    used += self._width(key) + self._width(desc)
                text += " " * max(0, inner - used)
            else:
                text = (theme.esc(style) if style else body) \
                    + self._pad(content, inner)
            put(i + 1, box + "│" + text + box + "│")
        hint = "아무 키나 누르면 닫힘 "
        put(height - 2, box + "│" + body + " " * inner + box + "│")
        if self._width(hint) + 2 > inner:
            hint = ""
        dashes = "─" * (inner - self._width(hint) - (1 if hint else 0))
        put(height - 1, box + "╰" + dashes + (" " if hint else "")
            + theme.esc(theme.MUTED) + hint + box + "╯")
        return ("".join(out) + "\x1b[0m").encode(errors="replace")

    # -- host add form ----------------------------------------------------------
    FORM_FIELDS = ("address", "name", "port", "key", "save", "cancel")
    FORM_TEXT = ("address", "name", "port")

    def _open_host_form(self, host=None):
        """Empty form adds a host; passing a saved host edits it."""
        keys = [("기본 키 자동 탐색", None)]
        if self.host_form:
            keys += list(self.host_form["keys"]())
        host = host or {}
        key = 0
        identity = host.get("identity")
        if identity:
            wanted = os.path.expanduser(identity)
            key = next((i for i, (_label, path) in enumerate(keys)
                        if path and os.path.expanduser(path) == wanted), None)
            if key is None:
                keys.append((os.path.basename(identity), identity))
                key = len(keys) - 1
        address = host.get("address", "")
        port = str(host["port"]) if host.get("port") else ""
        name = host.get("name", "")
        self.form = {"address": address, "port": port, "name": name,
                     "caret": {"address": len(address), "port": len(port),
                               "name": len(name)},
                     "view": {}, "keys": keys, "key": key,
                     "edit": host.get("name"),
                     "focus": 0, "error": None, "opened": time.time(),
                     "cursor": None, "hits": []}
        self.explorer_open = False
        self.reverse_open = False
        self.help_open = False
        if self._ime_saved is None:  # addresses are typed in Latin
            self._ime_saved = imswitch.to_latin()
        self._focus_dirty = True

    def _close_host_form(self):
        self.form = None
        self._restore_ime()
        self._focus_dirty = True

    def _form_animating(self):
        return self.form is not None and not self.form.get("full")

    def _form_submit(self):
        form = self.form
        address = form["address"].strip()
        if not address:
            form["error"] = "SSH 주소를 입력하세요 (user@host 또는 host)"
            form["focus"] = 0
            return None
        identity = form["keys"][form["key"]][1]
        extra = {"original": form["edit"]} if form.get("edit") else {}
        if form["name"].strip():
            extra["name"] = form["name"].strip()
        try:
            record = self.host_form["save"](address, form["port"].strip(),
                                            identity, **extra)
        except ValueError as exc:
            form["error"] = str(exc)
            return None
        self._close_host_form()
        self._sidebar_at = 0.0
        self._open_reverse_for_host(record)
        return None

    def _form_key(self, unit):
        form = self.form
        if form.get("kind") == "folder":
            return self._folder_key(unit)
        if form.get("kind") == "prompt":
            return self._prompt_key(unit)
        mouse = MOUSE_RE.match(unit)
        if mouse:
            if mouse.group(4) == b"M" and not int(mouse.group(1)) & 96:
                gx, gy = int(mouse.group(2)), int(mouse.group(3))
                for row, x0, x1, field in form["hits"]:
                    if gy == row and x0 <= gx < x1:
                        form["focus"] = self.FORM_FIELDS.index(field)
                        if field in form["caret"]:
                            form["caret"][field] = self._form_click_caret(
                                form, field, gx)
                        if field == "save":
                            return self._form_submit()
                        if field == "cancel":
                            self._close_host_form()
                            return None
                        if field == "key":
                            form["key"] = (form["key"] + 1) % len(form["keys"])
                        return None
                y0, x0, y1, x1 = form.get("box") or (0, 0, 10 ** 6, 10 ** 6)
                if not (y0 <= gy <= y1 and x0 <= gx <= x1):
                    self._close_host_form()  # click outside = cancel
            return None
        field = self.FORM_FIELDS[form["focus"]]
        if unit == b"\x1b":
            self._close_host_form()
            return None
        if unit in (b"\r", b"\n"):
            if field == "cancel":
                self._close_host_form()
                return None
            return self._form_submit()
        if unit in (b"\t", b"\x1b[B"):
            form["focus"] = (form["focus"] + 1) % len(self.FORM_FIELDS)
            return None
        if unit in (b"\x1b[Z", b"\x1b[A"):
            form["focus"] = (form["focus"] - 1) % len(self.FORM_FIELDS)
            return None
        caret = form["caret"]
        if unit in (b"\x1b[C", b"\x1b[D"):
            step = 1 if unit == b"\x1b[C" else -1
            if field == "key":
                form["key"] = (form["key"] + step) % len(form["keys"])
            elif field in ("save", "cancel"):
                form["focus"] = self.FORM_FIELDS.index(
                    "save" if field == "cancel" else "cancel")
            else:
                caret[field] = max(0, min(len(form[field]),
                                          caret[field] + step))
            return None
        if field not in self.FORM_TEXT:
            return None
        value, at = form[field], min(caret[field], len(form[field]))
        if unit in (b"\x1b[H", b"\x1bOH", b"\x1b[1~", b"\x01"):
            caret[field] = 0
            return None
        if unit in (b"\x1b[F", b"\x1bOF", b"\x1b[4~", b"\x05"):
            caret[field] = len(value)
            return None
        if unit in (b"\x7f", b"\x08"):
            if at:
                form[field] = value[:at - 1] + value[at:]
                caret[field] = at - 1
            form["error"] = None
            return None
        if unit in (b"\x1b[3~", b"\x04"):
            form[field] = value[:at] + value[at + 1:]
            form["error"] = None
            return None
        if unit == b"\x15":  # ^U: clear before the caret
            form[field] = value[at:]
            caret[field] = 0
            return None
        if unit.startswith(b"\x1b"):
            return None  # bracketed-paste markers and other sequences
        text = unit.decode(errors="ignore")
        if field == "port":
            text = "".join(c for c in text if c.isdigit())
        elif field == "name":
            text = "".join(c for c in text if not c.isspace())
        elif text.isspace():
            text = ""
        if text and text.isprintable():
            form[field] = value[:at] + text + value[at:]
            caret[field] = at + len(text)
            form["error"] = None
        return None

    def _form_click_caret(self, form, field, gx):
        """Caret index for a click at 1-based column gx in a text field."""
        col0, start = form["view"].get(field, (gx, 0))
        value, x, index = form[field], col0, start
        while index < len(value):
            w = self._width(value[index])
            if x + w > gx:
                break
            x += w
            index += 1
        return index

    def _form_lines(self, form, top, left, inner, body, dim):
        """Rows inside the box, each styled and exactly `inner` wide.
        Records click targets and the text cursor (1-based screen cells)."""
        label_w, field_w = 11, inner - 15
        focus = self.FORM_FIELDS[form["focus"]]
        lines = []

        def plain(text, style=body):
            lines.append(style + self._pad(text, inner))

        def field(label, name, shown, empty):
            on = focus == name
            row = top + len(lines) + 2
            col = left + 4 + label_w  # 0-based column of the input box
            form["hits"].append((row, col + 1, col + 1 + field_w, name))
            base = theme.esc(theme.FIELD if on else theme.FIELD_IDLE)
            text_style = theme.esc(theme.FIELD_HINT) if empty else base
            limit = field_w - 2
            if name in form["caret"]:
                value = form[name]
                caret = min(form["caret"][name], len(value))
                start = min(form["view"].get(name, (0, 0))[1], caret)
                while self._width(value[start:caret]) > limit:
                    start += 1  # scroll so the caret stays visible
                form["view"][name] = (col + 1, start)
                if not empty:
                    shown = value[start:]
                if on:
                    form["cursor"] = (row, col + 1 + (0 if empty else
                                      self._width(value[start:caret])))
            while self._width(shown) > limit and len(shown) > 1:
                shown = shown[:-1]
            lines.append(body + "  "
                         + (theme.esc(theme.ACCENT_BOLD) if on else body)
                         + self._pad(label, label_w) + text_style + " "
                         + self._pad(shown, field_w - 1) + body
                         + " " * (inner - 2 - label_w - field_w))

        address = form["address"].strip()
        derived = form.get("edit") or address and self.host_form and \
            self.host_form["derive"](address)
        key_label, key_path = form["keys"][form["key"]]
        name_hint = "%s (주소에서 자동)" % derived if derived else \
            "비우면 주소에서 자동"
        plain("")
        plain("  열린 세션은 그대로, 다음 접속부터 적용돼요" if form.get("edit")
              else "  저장하면 왼쪽 탭에서 바로 접속 · 리버스 할 수 있어요", dim)
        plain("")
        field("SSH 주소", "address", form["address"] or "user@host 또는 host",
              not form["address"])
        field("별칭", "name", form["name"] or name_hint, not form["name"])
        field("포트", "port", form["port"] or "22", not form["port"])
        field("키", "key", "‹ %s ›" % self._pad(key_label, field_w - 6).rstrip(),
              False)
        plain("")
        plain("  키 파일: %s" % key_path if key_path else
              "  키 파일: ~/.ssh/id_* 중 ssh가 고름", dim)
        if form["error"]:
            plain("  " + form["error"], theme.esc(theme.ERR))
        else:
            plain("")
        plain("")
        row = top + len(lines) + 2
        col = left + 1 + max(1, (inner - 24) // 2)  # 0-based
        text = body + " " * (col - left - 1)
        for name, label in (("save", "  저장  "), ("cancel", "  취소  ")):
            style = theme.esc(theme.SELECTED) if focus == name else \
                theme.esc(theme.BOLD)
            form["hits"].append((row, col, col + 2 + self._width(label),
                                 name))
            text += style + label + body + "    "
            col += self._width(label) + 4
        lines.append(text + " " * max(0, inner - (col - left - 1)))
        return lines

    def _form_chunk(self):
        form = self.form
        cancel = ("Esc 취소", "cancel")
        if form.get("kind") == "folder":
            return self._popup_chunk(
                form, "─ 리버스 작업 폴더 ",
                "Tab 완성 · ↑↓ 고르기 · Enter 변경 · Esc 취소 ",
                (("Enter 변경", "save"), cancel), 64, 16,
                self._folder_lines)
        if form.get("kind") == "prompt":
            return self._popup_chunk(
                form, "─ %s " % form["title"], "Enter 확인 · Esc 취소 ",
                (("Enter 확인", "save"), cancel), 54, 8, self._prompt_lines)
        return self._popup_chunk(
            form, "─ 호스트 수정 " if form.get("edit") else "─ 호스트 추가 ",
            "Tab 이동 · ←→ 키 선택 · Enter 저장 · Esc 취소 ",
            (("Enter 저장", "save"), cancel), 60, 14, self._form_lines)

    def _popup_chunk(self, form, title, hint, hint_hits, full_w, full_h,
                     lines_fn):
        """A centered popup box that pops in, filled by lines_fn once the
        animation ends; the hint words in the bottom edge are clickable."""
        cols, rows = self._winsize()
        full_w = min(full_w, cols - 2)
        elapsed = time.time() - form["opened"]
        t = min(1.0, max(0.0, elapsed / self.HELP_ANIM))
        grow = 1 - (1 - t) ** 3
        width = min(full_w, max(10, int(round(full_w * (0.6 + 0.4 * grow)))))
        height = min(full_h, max(3, int(round(full_h * (0.6 + 0.4 * grow)))),
                     rows - 1)
        inner = width - 2
        left = max(0, (cols - width) // 2)
        top = max(0, (rows - 1 - height) // 2)
        box = theme.esc(theme.LINE)
        body = theme.esc(theme.TEXT)
        dim = theme.esc(theme.MUTED)
        out = []
        form["hits"] = []
        form["cursor"] = None

        def put(row, text):
            out.append("\x1b[%d;%dH" % (top + row + 1, left + 1) + text)

        put(0, self._titled_edge(box, title, inner))
        blank = body + " " * inner
        lines = [blank] * (height - 2)
        if t >= 1.0:
            lines = lines_fn(form, top, left, inner, body, dim)
            form["full"] = True
        for i, text in enumerate(lines[:height - 2]):
            put(i + 1, box + "│" + text + box + "│")
        if self._width(hint) + 2 > inner:
            hint = ""
        dashes = "─" * (inner - self._width(hint) - (1 if hint else 0))
        put(height - 1, box + "╰" + dashes + (" " if hint else "")
            + theme.esc(theme.MUTED) + hint + box + "╯")
        form["box"] = (top + 1, left + 1, top + height, left + width)
        if hint and t >= 1.0:
            start = left + 3 + len(dashes)  # 1-based column of the hint
            for word, name in hint_hits:
                x0 = start + self._width(hint[:hint.index(word)])
                form["hits"].append((top + height, x0,
                                     x0 + self._width(word), name))
        return ("".join(out) + "\x1b[0m").encode(errors="replace")

    # -- context menu -----------------------------------------------------------
    # A small popup list at a screen cell: right-click menus (pane,
    # session) and confirmations. Items are dicts {"label", "do",
    # "danger"}; do() returns an AttachResult or None and may open the
    # next popup (the menu is already closed when it runs). MENU_SEP
    # draws a rule.
    MENU_SEP = {"label": "", "do": None, "sep": True}
    menu = None

    def _open_menu(self, items, gx, gy, title=None, confirm=False):
        selectable = [i for i, item in enumerate(items)
                      if item.get("do") and not item.get("sep")]
        self.menu = {"items": items, "x": gx, "y": gy, "title": title,
                     "sel": selectable[0] if selectable else 0,
                     "confirm": confirm, "hits": [], "box": None}
        self.help_open = False
        self.reverse_open = False
        self._focus_dirty = True

    def _menu_confirm(self, title, label, do):
        """Replace the menu with a yes/cancel pair at the same place."""
        x, y = self._menu_at
        self._open_menu([{"label": label, "do": do, "danger": True},
                         {"label": "취소", "do": lambda: None}],
                        x, y, title=title, confirm=True)

    _menu_at = (1, 1)

    def _menu_activate(self, index):
        menu = self.menu
        item = menu["items"][index] if 0 <= index < len(menu["items"]) \
            else None
        if not item or not item.get("do") or item.get("sep"):
            return None
        self._menu_at = (menu["x"], menu["y"])
        self.menu = None
        self._focus_dirty = True
        return item["do"]()

    def _menu_move(self, step):
        menu = self.menu
        count = len(menu["items"])
        index = menu["sel"]
        for _ in range(count):
            index = (index + step) % count
            item = menu["items"][index]
            if item.get("do") and not item.get("sep"):
                menu["sel"] = index
                return

    def _menu_key(self, unit):
        menu = self.menu
        mouse = MOUSE_RE.match(unit)
        if mouse:
            button = int(mouse.group(1))
            if mouse.group(4) != b"M" or button & 96:
                return None  # releases, drags and the wheel
            gx, gy = int(mouse.group(2)), int(mouse.group(3))
            for row, x0, x1, index in menu["hits"]:
                if gy == row and x0 <= gx < x1:
                    return self._menu_activate(index)
            y0, x0, y1, x1 = menu["box"] or (0, 0, -1, -1)
            if not (y0 <= gy <= y1 and x0 <= gx <= x1):
                self.menu = None  # click outside = cancel
                self._focus_dirty = True
            return None
        key = latin_key(unit.decode(errors="ignore"))
        if unit == b"\x1b" or key == "q" or (menu["confirm"] and key == "n"):
            self.menu = None
            self._focus_dirty = True
        elif unit in (b"\x1b[A", b"\x1b[Z") or key == "k":
            self._menu_move(-1)
        elif unit in (b"\x1b[B", b"\t") or key == "j":
            self._menu_move(1)
        elif menu["confirm"] and key == "y":
            return self._menu_activate(0)
        elif key in ("\r", "\n", " "):
            return self._menu_activate(menu["sel"])
        return None

    def _titled_edge(self, box, title, inner, lead=""):
        """A popup's top edge with its title in the accent colour."""
        if self._width(lead + title) > inner:
            title = self._pad(title, max(0, inner - self._width(lead)))
        fill = "─" * max(0, inner - self._width(lead + title))
        return (box + "╭" + lead + theme.esc(theme.ACCENT_BOLD) + title
                + box + fill + "╮")

    def _menu_chunk(self):
        menu = self.menu
        cols, rows = self._winsize()
        labels = [item["label"] for item in menu["items"]]
        title = " %s " % menu["title"] if menu["title"] else ""
        inner = max([self._width(l) + 4 for l in labels]
                    + [self._width(title) + 2, 16])
        inner = min(inner, cols - 2)
        width, height = inner + 2, len(labels) + 2
        left = max(0, min(menu["x"] - 1, cols - width))  # 0-based
        top = max(0, min(menu["y"] - 1, rows - 1 - height))
        box = theme.esc(theme.LINE)
        body = theme.esc(theme.TEXT)
        out = []
        menu["hits"] = []

        def put(row, text):
            out.append("\x1b[%d;%dH" % (top + row + 1, left + 1) + text)

        put(0, self._titled_edge(box, title, inner,
                                 lead="─" if title else ""))
        for i, item in enumerate(menu["items"]):
            if item.get("sep"):
                put(i + 1, box + "├" + "─" * inner + "┤")
                continue
            on = i == menu["sel"]
            if on:
                style = theme.esc(theme.SELECTED)
            elif item.get("info"):
                style = theme.esc(theme.ACCENT)
            elif not item.get("do"):
                style = theme.esc(theme.MUTED)
            elif item.get("danger"):
                style = theme.esc(theme.ERR)
            else:
                style = body
            put(i + 1, box + "│" + style
                + self._pad(("▸ " if on else "  ") + item["label"], inner)
                + box + "│")
            if item.get("do"):
                menu["hits"].append((top + i + 2, left + 2,
                                     left + 2 + inner, i))
        put(height - 1, box + "╰" + "─" * inner + "╯")
        menu["box"] = (top + 1, left + 1, top + height, left + width)
        return ("".join(out) + "\x1b[0m").encode(errors="replace")

    # -- menus built on it ------------------------------------------------------
    def _pane_menu(self, pane_id, gx, gy):
        """Right-click on a pane: everything C-b does to a pane."""
        runtime = self._runtime(pane_id)
        zoomed = bool(self._window and self._window.get("zoomed"))
        items = [
            {"label": "좌우로 분할",
             "do": lambda: AttachResult("split-v", pane_id)},
            {"label": "위아래로 분할",
             "do": lambda: AttachResult("split-h", pane_id)},
            {"label": "확대 해제" if zoomed else "확대",
             "do": lambda: AttachResult("zoom", pane_id)},
        ]
        if not zoomed and len(self.runtimes) > 1:
            items.append({"label": "자리 바꾸기…",
                          "do": lambda: self._start_swap(pane_id)})
            items.append({"label": "분할 방향 바꾸기 (좌우 ↔ 위아래)",
                          "do": lambda: self._flip_split(pane_id) and None})
        if self._move_targets(pane_id):
            items.append({"label": "다른 윈도우로 옮기기…",
                          "do": lambda: self._move_menu(pane_id)})
        root = self._reverse_root(runtime)
        if root:
            items[:0] = [{"label": "작업 폴더", "do": None, "info": True},
                         {"label": self._short_path(root, 40), "do": None,
                          "info": True},
                         self.MENU_SEP]
            items.append({"label": "작업 폴더 바꾸기…",
                          "do": lambda: self._open_folder_form(pane_id)})
            if self._provider_choices(runtime):
                items.append({"label": "에이전트 바꾸기…",
                              "do": lambda: self._provider_menu(pane_id)})
        items += [self.MENU_SEP,
                  {"label": "새 윈도우", "do": lambda: AttachResult("new")},
                  {"label": "윈도우 이름 바꾸기…",
                   "do": self._rename_window_prompt},
                  self.MENU_SEP,
                  {"label": "pane 닫기…", "danger": True,
                   "do": lambda: self._confirm_kill_pane(pane_id)}]
        self._open_menu(items, gx, gy)

    def _move_targets(self, pane_id):
        """[(label, window index or None = new window)] a pane can move to."""
        tabs = self.windows_provider() if self.windows_provider else []
        targets = [("%d:%s" % (i, name), i)
                   for i, (name, current) in enumerate(tabs) if not current]
        if len(self.runtimes) > 1:
            targets.append(("+ 새 윈도우", None))
        return targets

    REMOTE_PROVIDERS = ("claude", "codex", "grok", "agy")

    def _provider_choices(self, runtime):
        """Agents a reverse pane could switch to (not the one it runs).
        A local sandbox only ever runs the test agent."""
        meta = (runtime.pane.get("meta") or {}) if runtime else {}
        if not meta.get("client_root") or not meta.get("remote_host"):
            return []
        return [p for p in self.REMOTE_PROVIDERS
                if p != meta.get("provider")]

    def _provider_menu(self, pane_id):
        runtime = self._runtime(pane_id)
        current = (runtime.pane.get("meta") or {}).get("provider", "?") \
            if runtime else "?"
        items = [{"label": "지금: %s" % current, "do": None, "info": True},
                 self.MENU_SEP]
        items += [{"label": "%s (새 대화)" % provider,
                   "do": (lambda provider=provider:
                          AttachResult("reverse-provider",
                                       (pane_id, provider)))}
                  for provider in self._provider_choices(runtime)]
        x, y = self._menu_at
        self._open_menu(items, x, y, title="어느 에이전트로?")

    def _move_menu(self, pane_id):
        items = [{"label": label,
                  "do": (lambda index=index:
                         AttachResult("move-pane", (pane_id, index)))}
                 for label, index in self._move_targets(pane_id)]
        x, y = self._menu_at
        self._open_menu(items, x, y, title="어느 윈도우로?")

    def _short_path(self, path, limit):
        """~-abbreviated path, its head elided to fit `limit` cells."""
        text = self._tilde(path)
        if self._width(text) <= limit:
            return text
        kept = ""
        for char in reversed(text):
            if self._width(kept) + char_width(char) > limit - 1:
                break
            kept = char + kept
        return "…" + kept

    def _window_menu(self, index, gx, gy):
        """Right-click on a window tab: switch, rename, close."""
        tabs = self.windows_provider() if self.windows_provider else []
        if not 0 <= index < len(tabs):
            return
        name, current = tabs[index]
        items = []
        if not current:
            items.append({"label": "이 윈도우로 이동",
                          "do": lambda: AttachResult("switch",
                                                     ("index", index))})
        items += [{"label": "이름 바꾸기…",
                   "do": lambda: self._rename_window_prompt(index)},
                  self.MENU_SEP,
                  {"label": "윈도우 닫기…", "danger": True,
                   "do": lambda: self._menu_confirm(
                       "%d:%s 닫을까요?" % (index, name),
                       "닫기 (안의 pane 모두 종료)",
                       lambda: AttachResult("kill-window", index))}]
        self._open_menu(items, gx, gy, title="%d:%s" % (index, name))

    def _confirm_kill_pane(self, pane_id):
        runtime = self._runtime(pane_id)
        name = runtime.pane.get("name", "pane") if runtime else "pane"
        tabs = self.windows_provider() if self.windows_provider else []
        if len(self.runtimes) <= 1 and len(tabs) <= 1:
            # The session's last pane: closing it ends the session too.
            self._menu_confirm(
                "마지막 pane — 세션 %s도 닫혀요" % self._session_name,
                "닫기 (세션 종료)",
                lambda: AttachResult("kill-pane", (pane_id, True)))
            return
        self._menu_confirm("%s 닫을까요?" % name, "닫기 (프로그램 종료)",
                           lambda: AttachResult("kill-pane", (pane_id, True)))

    def _session_where_rows(self, name):
        """Info rows naming where a session runs (reverse / ssh)."""
        info = next((s for s in (self._sidebar_data or {}).get("sessions")
                     or [] if s.get("name") == name), {})
        if "host" not in info:
            return []
        host = info["host"]
        if host is None:
            label = "이 컴퓨터 (로컬 샌드박스)"
        elif host[1] and host[0] != host[1]:
            label = "%s — %s" % (host[0], host[1])
        else:
            label = host[0] or "?"
        rows = [{"label": "호스트  " + self._short_path(label, 36),
                 "do": None, "info": True}]
        if info.get("provider"):
            rows.append({"label": "에이전트  " + info["provider"],
                         "do": None, "info": True})
        if info.get("folder"):
            rows.append({"label": "폴더  " + self._short_path(info["folder"],
                                                            36),
                         "do": None, "info": True})
        return rows + [self.MENU_SEP]

    def _session_menu(self, name, current, gx, gy):
        items = self._session_where_rows(name)
        if not current:
            items.append({"label": "이 세션으로 이동",
                          "do": lambda: AttachResult("switch-session",
                                                     name)})
        info = next((s for s in self._sidebar_data.get("sessions", [])
                     if s.get("name") == name), {})
        if info.get("agents", 0) >= 2:  # agents that can talk
            items.append({"label": "에이전트 메시지 기록…",
                          "do": lambda: self._messages_menu(name)})
        items += [{"label": "이름 바꾸기…",
                   "do": lambda: self._rename_session_prompt(name)},
                  self.MENU_SEP,
                  {"label": "세션 삭제…", "danger": True,
                   "do": lambda: self._confirm_kill_session(name)}]
        self._open_menu(items, gx, gy, title=name)

    def _messages_menu(self, name):
        """The last messages the agents of a session exchanged."""
        entries = []
        if self.messages_provider:
            try:
                entries = self.messages_provider(name) or []
            except Exception:
                entries = []
        width = 56
        items = []
        for entry in entries[-12:]:
            head = "%s %s → %s" % (
                time.strftime("%H:%M", time.localtime(entry["at"])),
                entry.get("from_label", "?"), entry.get("to_label", "?"))
            text = " ".join(str(entry.get("text", "")).split())
            items.append({"label": self._fit(head, width)[0], "do": None,
                          "info": True})
            items.append({"label": "  " + self._fit(text, width - 2)[0],
                          "do": None, "info": True})
        if not items:
            items = [{"label": "아직 주고받은 메시지가 없어요", "do": None,
                      "info": True}]
        x, y = self._menu_at
        self._open_menu(items, x, y, title="%s · 에이전트 메시지" % name)

    def _host_menu(self, host, gx, gy):
        """A host's popup, shaped like a session's: connect, run an agent
        there, check it, edit or delete it."""
        def reverse():
            self._open_reverse_for_host(host)
            self.reverse_stage = "provider"
            self.reverse_sel = 0

        def disconnect():
            self._sidebar_at = 0.0
            return AttachResult("host-disconnect", host)

        def delete():
            if self.host_form and "delete" in self.host_form:
                self._flash(self.host_form["delete"](host))
            self._sidebar_at = 0.0
        connected = bool(host.get("ssh_session"))
        items = [{"label": "SSH 세션으로 이동" if connected
                  else "SSH 접속 (터미널 열기)",
                  "do": lambda: AttachResult("ssh-connect", host)}]
        if connected:
            items.append({"label": "SSH 연결 끊기", "do": disconnect})
        items += [{"label": "리버스 에이전트 실행 →", "do": reverse},
                  {"label": "키·연결 확인",
                   "do": lambda: AttachResult("host-check", host)},
                  self.MENU_SEP,
                  {"label": "호스트 수정…",
                   "do": lambda: self._open_host_form(host)},
                  {"label": "호스트 삭제…", "danger": True,
                   "do": lambda: self._menu_confirm(
                       "%s 삭제할까요?" % host.get("name", "?"),
                       "삭제 (열린 세션은 그대로)", delete)}]
        self._open_menu(items, gx, gy, title=host.get("name", "?"))

    def _confirm_kill_session(self, name):
        self._menu_confirm("%s 삭제할까요?" % name, "삭제 (실행 중인 것 모두 종료)",
                           lambda: AttachResult("kill-session", name))

    def _sessions_menu(self):
        """C-b s: pick a session from a popup list."""
        sessions = (self._sidebar_data or {}).get("sessions") or []
        if not sessions:
            return AttachResult("choose")
        items = [{"label": ("● " if s.get("current") else "  ") + s["name"],
                  "do": (lambda n=s["name"]:
                         AttachResult("switch-session", n))}
                 for s in sessions]
        cols, rows = self._winsize()
        self._open_menu(items, max(1, cols // 2 - 12),
                        max(1, (rows - len(items)) // 2), title="세션")
        current = [i for i, s in enumerate(sessions) if s.get("current")]
        if current:
            self.menu["sel"] = current[0]
        return None

    # -- one-line text prompt (rename) -------------------------------------------
    def _open_prompt(self, title, label, value, submit, note=""):
        """submit(text) returns an error string (prompt stays), or an
        AttachResult / None (prompt closes)."""
        self.form = {"kind": "prompt", "title": title, "label": label,
                     "value": value, "caret": {"value": len(value)},
                     "view": {}, "error": None, "note": note,
                     "submit": submit, "opened": time.time(),
                     "cursor": None, "hits": []}
        self.explorer_open = False
        self.reverse_open = False
        self.help_open = False
        self._focus_dirty = True

    def _prompt_submit(self):
        form = self.form
        result = form["submit"](form["value"].strip())
        if isinstance(result, str):
            form["error"] = result
            return None
        self._close_host_form()
        return result

    def _prompt_key(self, unit):
        form = self.form
        mouse = MOUSE_RE.match(unit)
        if mouse:
            if mouse.group(4) != b"M" or int(mouse.group(1)) & 96:
                return None
            gx, gy = int(mouse.group(2)), int(mouse.group(3))
            for row, x0, x1, target in form["hits"]:
                if gy == row and x0 <= gx < x1:
                    if target == "save":
                        return self._prompt_submit()
                    if target == "cancel":
                        self._close_host_form()
                    else:
                        form["caret"]["value"] = self._form_click_caret(
                            form, "value", gx)
                    return None
            y0, x0, y1, x1 = form.get("box") or (0, 0, 10 ** 6, 10 ** 6)
            if not (y0 <= gy <= y1 and x0 <= gx <= x1):
                self._close_host_form()
            return None
        if unit == b"\x1b":
            self._close_host_form()
            return None
        if unit in (b"\r", b"\n"):
            return self._prompt_submit()
        if self._text_edit(form, "value", unit):
            form["error"] = None
        return None

    def _prompt_lines(self, form, top, left, inner, body, dim):
        label_w = max(8, self._width(form["label"]) + 2)
        lines = [body + " " * inner]
        lines.append(self._text_field(
            form, "value", top + len(lines) + 2, left + 4 + label_w,
            inner - label_w - 6, form["label"], label_w, body, inner))
        lines.append(body + " " * inner)
        if form["error"]:
            lines.append(theme.esc(theme.ERR)
                         + self._pad("  " + form["error"], inner))
        else:
            lines.append(dim + self._pad("  " + form["note"], inner))
        lines.append(body + " " * inner)
        lines.append(self._popup_buttons(form, top + len(lines) + 2, left,
                                         inner, body,
                                         (("save", "  확인  "),
                                          ("cancel", "  취소  "))))
        return lines

    def _popup_buttons(self, form, row, left, inner, body, buttons):
        """A centred row of buttons; records their click targets."""
        col = left + 1 + max(1, (inner - 24) // 2)  # 0-based
        text = body + " " * (col - left - 1)
        for name, label in buttons:
            form["hits"].append((row, col, col + 2 + self._width(label),
                                 name))
            text += theme.esc(theme.BOLD) + label + body + "    "
            col += self._width(label) + 4
        return text + " " * max(0, inner - (col - left - 1))

    @staticmethod
    def _name_error(name):
        try:
            registry_mod.validate_name(name)
        except ValueError:
            return "글자·숫자·_ . - 만 쓸 수 있어요 (공백 없이, 64자까지)"
        return None

    def _rename_window_prompt(self, index=None):
        """Rename the shown window, or the window at tab `index`."""
        current = (self._window or {}).get("name", "")
        tabs = self.windows_provider() if self.windows_provider else []
        if index is not None and 0 <= index < len(tabs):
            current = tabs[index][0]

        def submit(name):
            if not name or name == current:
                return None
            return self._name_error(name) or AttachResult(
                "rename-window", name if index is None else (index, name))
        self._open_prompt("윈도우 이름", "이름", current, submit,
                          "하단 탭에 보이는 이름이에요")

    def _rename_session_prompt(self, old):
        taken = set(s["name"] for s in
                    (self._sidebar_data or {}).get("sessions") or [])

        def submit(name):
            if not name or name == old:
                return None
            if name in taken:
                return "이미 있는 세션 이름이에요"
            return self._name_error(name) or \
                AttachResult("rename-session", (old, name))
        self._open_prompt("세션 이름", "이름", old, submit,
                          "%s 세션의 새 이름" % old)

    # -- reverse folder popup -------------------------------------------------
    FOLDER_ROWS = 6

    @staticmethod
    def _reverse_root(runtime):
        """The client folder a reverse-agent pane works on, else None."""
        if runtime is None:
            return None
        return (runtime.pane.get("meta") or {}).get("client_root")

    @staticmethod
    def _tilde(path):
        home = os.path.expanduser("~")
        if path == home or path.startswith(home + os.sep):
            return "~" + path[len(home):]
        return path

    def _open_folder_form(self, pane_id):
        """Popup that moves a reverse pane to another client folder."""
        root = self._reverse_root(self._runtime(pane_id))
        if not root:
            self._flash("리버스 에이전트 pane에서만 폴더를 바꿀 수 있어요")
            return
        text = self._tilde(root).rstrip("/") + "/"
        self.form = {"kind": "folder", "pane": pane_id, "current": root,
                     "path": text, "caret": {"path": len(text)},
                     "view": {}, "sel": -1, "scroll": 0, "error": None,
                     "opened": time.time(), "cursor": None, "hits": []}
        self.explorer_open = False
        self.reverse_open = False
        self.help_open = False
        if self.sidebar_focus:
            self._leave_sidebar()
        self._focus_dirty = True

    def _folder_target(self, text):
        """Absolute path for the typed text (relative = from the current
        folder), without resolving symlinks the user typed."""
        return os.path.normpath(os.path.join(
            self.form["current"], os.path.expanduser(text.strip())))

    def _folder_matches(self):
        """Sub-folders of the typed path's parent starting with its last
        component (case-insensitive; dot-folders only when asked for)."""
        form = self.form
        text = form["path"]
        head, prefix = text[:text.rfind("/") + 1], text[text.rfind("/") + 1:]
        key = (head, prefix)
        if form.get("match_key") == key:
            return form["matches"]
        base = self._folder_target(head) if head else form["current"]
        names = []
        try:
            with os.scandir(base) as entries:
                for entry in entries:
                    if prefix and not entry.name.lower().startswith(
                            prefix.lower()):
                        continue
                    if entry.name.startswith(".") and \
                            not prefix.startswith("."):
                        continue
                    try:
                        if entry.is_dir():
                            names.append(entry.name)
                    except OSError:
                        continue
        except OSError:
            pass
        names.sort(key=lambda n: (n.lower(), n))
        form["match_key"], form["matches"] = key, names[:500]
        return form["matches"]

    def _folder_set(self, text):
        form = self.form
        form["path"] = text
        form["caret"]["path"] = len(text)
        form["sel"], form["scroll"], form["error"] = -1, 0, None

    def _folder_pick(self, index):
        """Descend into a listed folder (fills the path, keeps the popup)."""
        text = self.form["path"]
        names = self._folder_matches()
        if 0 <= index < len(names):
            self._folder_set(text[:text.rfind("/") + 1] + names[index] + "/")

    def _folder_complete(self):
        """Tab: one match → fill it; several → extend to their common
        prefix, or start choosing from the list."""
        form = self.form
        names = self._folder_matches()
        if not names:
            return
        if len(names) == 1:
            self._folder_pick(0)
            return
        text = form["path"]
        typed = text[text.rfind("/") + 1:]
        common = os.path.commonprefix([n.lower() for n in names])
        if len(common) > len(typed):
            self._folder_set(text[:text.rfind("/") + 1]
                             + names[0][:len(common)])
        else:
            form["sel"] = (form["sel"] + 1) % len(names)

    def _folder_submit(self):
        form = self.form
        target = self._folder_target(form["path"])
        if not form["path"].strip() or not os.path.isdir(target):
            form["error"] = "폴더가 아니에요: %s" % self._tilde(target)
            return None
        if os.path.realpath(target) == os.path.realpath(form["current"]):
            form["error"] = "지금 작업 폴더와 같아요"
            return None
        pane_id = form["pane"]
        self._close_host_form()
        return AttachResult("reverse-folder", (pane_id, target))

    def _folder_key(self, unit):
        form = self.form
        mouse = MOUSE_RE.match(unit)
        if mouse:
            button = int(mouse.group(1))
            if button in (64, 65):
                names = self._folder_matches()
                if names:
                    step = 1 if button == 65 else -1
                    form["sel"] = max(0, min(len(names) - 1,
                                             form["sel"] + step))
                return None
            if mouse.group(4) != b"M" or button & 96:
                return None
            gx, gy = int(mouse.group(2)), int(mouse.group(3))
            for row, x0, x1, target in form["hits"]:
                if gy == row and x0 <= gx < x1:
                    if target == "save":
                        return self._folder_submit()
                    if target == "cancel":
                        self._close_host_form()
                    elif target == "path":
                        form["caret"]["path"] = self._form_click_caret(
                            form, "path", gx)
                    else:
                        self._folder_pick(target[1])
                    return None
            y0, x0, y1, x1 = form.get("box") or (0, 0, 10 ** 6, 10 ** 6)
            if not (y0 <= gy <= y1 and x0 <= gx <= x1):
                self._close_host_form()  # click outside = cancel
            return None
        if unit == b"\x1b":
            self._close_host_form()
            return None
        if unit in (b"\r", b"\n"):
            if form["sel"] >= 0:
                self._folder_pick(form["sel"])
                return None
            return self._folder_submit()
        if unit == b"\t":
            self._folder_complete()
            return None
        if unit in (b"\x1b[A", b"\x1b[B", b"\x1b[Z"):
            names = self._folder_matches()
            if names:
                step = 1 if unit == b"\x1b[B" else -1
                form["sel"] = max(-1, min(len(names) - 1, form["sel"] + step))
            return None
        if self._text_edit(form, "path", unit, path=True):
            form["sel"], form["scroll"], form["error"] = -1, 0, None
        return None

    def _text_edit(self, form, field, unit, path=False):
        """Line editing for a popup text field (caret moves, Home/End,
        ^A ^E ^U ^W, Backspace/Delete, typing). True if the text changed."""
        value = form[field]
        caret = form["caret"]
        at = min(caret[field], len(value))
        if unit in (b"\x1b[C", b"\x1b[D"):
            step = 1 if unit == b"\x1b[C" else -1
            caret[field] = max(0, min(len(value), at + step))
            return False
        if unit in (b"\x1b[H", b"\x1bOH", b"\x1b[1~", b"\x01"):
            caret[field] = 0
            return False
        if unit in (b"\x1b[F", b"\x1bOF", b"\x1b[4~", b"\x05"):
            caret[field] = len(value)
            return False
        if unit in (b"\x7f", b"\x08"):
            if not at:
                return False
            value, at = value[:at - 1] + value[at:], at - 1
        elif unit in (b"\x1b[3~", b"\x04"):
            value = value[:at] + value[at + 1:]
        elif unit == b"\x15":  # ^U: clear before the caret
            value, at = value[at:], 0
        elif unit == b"\x17":  # ^W: previous word / path component
            cut = value[:at].rstrip("/" if path else " ")
            cut = cut[:cut.rfind("/" if path else " ") + 1]
            value, at = cut + value[at:], len(cut)
        elif unit.startswith(b"\x1b"):
            return False  # bracketed-paste markers and other sequences
        else:
            text = unit.decode(errors="ignore").replace("\n", "")
            if not (text and text.isprintable()):
                return False
            value, at = value[:at] + text + value[at:], at + len(text)
        form[field], caret[field] = value, at
        return True

    def _text_field(self, form, field, row, col, width, label, label_w,
                    body, inner):
        """One labelled input box line; col is the 0-based column of the
        box. Records the click target and the text cursor."""
        form["hits"].append((row, col + 1, col + 1 + width, field))
        value = form[field]
        caret = min(form["caret"][field], len(value))
        start = min(form["view"].get(field, (0, 0))[1], caret)
        while self._width(value[start:caret]) > width - 2:
            start += 1
        form["view"][field] = (col + 1, start)
        form["cursor"] = (row, col + 1 + self._width(value[start:caret]))
        return (body + "  " + theme.esc(theme.ACCENT_BOLD)
                + self._pad(label, label_w) + theme.esc(theme.FIELD) + " "
                + self._pad(value[start:], width - 1) + body
                + " " * max(0, inner - 2 - label_w - width))

    def _folder_lines(self, form, top, left, inner, body, dim):
        """Rows of the folder popup: current folder, the path field, the
        matching sub-folders and a note; records hits and the cursor."""
        label_w, field_w = 9, inner - 13
        lines = []

        def plain(text, style=body):
            lines.append(style + self._pad(text, inner))

        def row():
            return top + len(lines) + 2  # 1-based screen row of next line

        plain("")
        plain("  %s%s" % (self._pad("지금", label_w),
                          self._tilde(form["current"])), dim)
        lines.append(self._text_field(form, "path", row(),
                                      left + 4 + label_w, field_w, "새 폴더",
                                      label_w, body, inner))
        plain("")
        names = self._folder_matches()
        visible = self.FOLDER_ROWS
        sel = form["sel"]
        if sel >= 0:
            if sel < form["scroll"]:
                form["scroll"] = sel
            elif sel >= form["scroll"] + visible:
                form["scroll"] = sel - visible + 1
        form["scroll"] = max(0, min(form["scroll"],
                                    max(0, len(names) - visible)))
        for i in range(visible):
            index = form["scroll"] + i
            if index >= len(names):
                if i == 0:
                    plain("    (하위 폴더 없음)", dim)
                else:
                    plain("")
                continue
            more = (i == visible - 1 and index < len(names) - 1)
            label = "… 외 %d개" % (len(names) - index) if more \
                else names[index] + "/"
            on = index == sel and not more
            style = theme.esc(theme.SELECTED) if on else body
            if not more:
                form["hits"].append((row(), left + 4,
                                     left + 2 + inner - 2, ("pick", index)))
            lines.append(body + "  " + style
                         + self._pad(("▸ " if on else "  ") + label,
                                     inner - 4) + body + "  ")
        plain("")
        if form["error"]:
            plain("  " + form["error"], theme.esc(theme.ERR))
        else:
            plain("  이 폴더에서 에이전트를 새 대화로 다시 시작해요", dim)
        plain("")
        lines.append(self._popup_buttons(form, row(), left, inner, body,
                                         (("save", "  변경  "),
                                          ("cancel", "  취소  "))))
        return lines

    def _explorer_chunk(self):
        """Drawn exactly like the Hosts sidebar it replaces: same width,
        no box, one row per entry, the same divider line on the right."""
        _x, _y, _w, area_h = self._area()
        content = self._sidebar_span()[0]
        top = self.TOP
        refresh = "↻ "
        room = content - self._width(refresh) - 1
        title = self.explorer_path or ""
        if self._width(title) > room:  # keep the path's tail, by width
            kept, used = "", 0
            for char in reversed(title):
                w = char_width(char)
                if used + w > room - 1:
                    break
                kept = char + kept
                used += w
            title = "…" + kept
        title_style = theme.ACCENT_BOLD if self.explorer_focus \
            else theme.MUTED
        line = theme.besc(theme.LINE) + "│".encode() + b"\x1b[0m"
        out = [("\x1b[%d;1H" % (top + 1)).encode() + theme.besc(title_style)
               + self._pad(" " + title, content - self._width(refresh))
               .encode() + theme.besc(theme.ACCENT) + refresh.encode() + line]
        self._explorer_refresh_hit = (content - self._width(refresh) + 1,
                                      content + 1)
        visible = max(1, area_h - 1)
        if self.explorer_sel < self.explorer_scroll:
            self.explorer_scroll = self.explorer_sel
        if self.explorer_sel >= self.explorer_scroll + visible:
            self.explorer_scroll = self.explorer_sel - visible + 1
        for row in range(visible):
            index = self.explorer_scroll + row
            if index < len(self.explorer_entries):
                name, is_dir, _path = self.explorer_entries[index]
                label = "  " + name + ("/" if is_dir else "")
                selected = index == self.explorer_sel
            else:
                label, selected = "", False
            style = theme.TEXT
            if selected:
                style = theme.SELECTED if self.explorer_focus \
                    else theme.ACCENT_BOLD
            out.append(("\x1b[%d;1H" % (row + 2 + top)).encode()
                       + theme.besc(style)
                       + self._pad(label, content).encode() + line)
        return b"".join(out)

    REPEAT_TIME = 0.5

    # C-b then Ctrl+letter = C-b letter. A Korean input method holds a
    # plain letter in its composition until the next key (so `C-b d` would
    # wait for 한/영), but passes Ctrl+letter straight through. Tab, Enter
    # and Ctrl-J keep their own meaning.
    CTRL_AS_KEY = frozenset(range(1, 27)) - {9, 10, 13}

    def _prefix_unit(self, unit, rects):
        if unit == PREFIX:
            active = self._active()
            if active is not None:
                active.conn.send("D", PREFIX)
            return None
        if len(unit) == 1 and unit[0] in self.CTRL_AS_KEY:
            unit = bytes([unit[0] + 0x60])  # Ctrl-D -> d
        if unit.startswith(b"\x1b"):
            # Arrow keys arrive as CSI/SS3 sequences.
            final = unit[-1:]
            direction = {b"A": "up", b"B": "down", b"C": "right",
                         b"D": "left"}.get(final)
            if direction and self._focus_direction(direction, rects):
                self._focus_dirty = True
            if direction:
                self._repeat_until = time.time() + self.REPEAT_TIME
            return None
        key = latin_key(unit.decode(errors="ignore"))
        if key == "d":
            return AttachResult("detach")
        if key == "%":
            return AttachResult("split-v", self.active_id)
        if key == '"':
            return AttachResult("split-h", self.active_id)
        if key in ("o", "\t"):
            if self._focus_cycle(rects):
                self._focus_dirty = True
            return None
        if key == "z":
            return AttachResult("zoom", self.active_id)
        if key == " ":
            self._flip_split()
            return None
        if key in ("{", "}"):
            self._swap_step(-1 if key == "{" else 1)
            return None
        if key == "!":
            if len(self.runtimes) > 1:  # tmux break-pane
                return AttachResult("move-pane", (self.active_id, None))
            self._flash("pane이 하나뿐이라 떼어낼 수 없어요")
            return None
        if key == "e":
            self._toggle_explorer()
            return None
        if key == "a":
            self._toggle_reverse()
            return None
        if key == "f":
            self._open_folder_form(self.active_id)
            return None
        if key == "h":
            if self.sidebar_focus:
                self._leave_sidebar()
            else:
                self._focus_sidebar()
            return None
        if key == "c":
            return AttachResult("new")
        if key == "n":
            return AttachResult("switch", 1)
        if key == "p":
            return AttachResult("switch", -1)
        if key.isdigit():
            return AttachResult("switch", ("index", int(key)))
        if key == "s":
            return self._sessions_menu()
        if key == ",":
            self._rename_window_prompt()
            return None
        if key == "$":
            self._rename_session_prompt(self._session_name)
            return None
        if key == "m":
            # The right-click menu from the keyboard: in hosts whose own
            # context menu covers crow's (Orca, some web terminals).
            rect = rects.get(self.active_id)
            if rect:
                self._pane_menu(self.active_id, rect[0] + rect[2] // 2 - 8,
                                rect[1] + rect[3] // 2)
            return None
        if key == "x":
            rect = rects.get(self.active_id)
            self._menu_at = (rect[0] + rect[2] // 2 - 8,
                             rect[1] + rect[3] // 2) if rect else (1, 1)
            self._confirm_kill_pane(self.active_id)
            return None
        if key == "?":
            self.help_open = True
            self._help_opened_at = time.time()
            self._help_full = False
            self._focus_dirty = True
            return None
        return None  # unknown prefix keys are swallowed, like tmux
