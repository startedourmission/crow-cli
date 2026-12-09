"""crow's colours, in one place.

Nothing paints a background except a selection: the sidebar, status bar
and popups sit on the terminal's own background, so crow looks at home in
light and dark terminals alike. One accent (violet) marks where you are;
greys carry everything secondary; green / orange / red are for state only.
Mid-range 256-colour values are used so each one reads on both a white and
a black background.

Every token is an SGR parameter string that starts with a reset ("0;"),
so a style never inherits attributes from what came before it.
"""

TEXT = "0"                         # terminal default fore/background
BOLD = "0;1"
MUTED = "0;38;5;244"               # secondary text, hints, empty states
LINE = "0;38;5;245"                # pane borders, popup frames, dividers
ACCENT = "0;38;5;98"               # where you are, titles, actions
ACCENT_BOLD = "0;1;38;5;98"
SELECTED = "0;1;48;5;98;38;5;231"  # the highlighted row / tab / button
OK = "0;38;5;35"                   # connected, running
WARN = "0;38;5;172"                # waiting, reconnecting
ERR = "0;38;5;167"                 # failed, dropped, dangerous actions
ERR_BOLD = "0;1;38;5;167"
ALERT = "0;1;48;5;167;38;5;231"    # a failure notice that must be seen
FIELD = "0;4"                      # text input being edited (underlined)
FIELD_IDLE = "0;4;38;5;244"        # another input of the same form
FIELD_HINT = "0;4;38;5;244"        # placeholder text in an empty input


def esc(token):
    """The escape sequence for a token, as str."""
    return "\x1b[%sm" % token


def besc(token):
    """The escape sequence for a token, as bytes."""
    return ("\x1b[%sm" % token).encode()


# Status words the sidebar shows, by the colour that should carry them.
STATE_TONE = {"연결됨": OK, "실행 중": OK,
              "재접속 대기": WARN, "연결 중": WARN, "대기": WARN, "브리지 끊김": WARN}
