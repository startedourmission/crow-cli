"""crow-cli command line: a tmux/herdr-like terminal program built only
from Crow's reverse agent + its removed persistent-session runtime."""
import argparse
import getpass
import glob
import hashlib
import json
import os
import posixpath
import random
import re
import secrets
import shlex
import signal
import socket
import subprocess
import tempfile
import sys
import threading
import time
import uuid

from . import __version__, daemon as daemon_mod, registry as registry_mod
from . import clipimage, reverse as reverse_mod, tools as tools_mod
from . import messages as messages_mod
from .client import Client

ENTRY = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "crow")


def eprint(*args):
    print(*args, file=sys.stderr)


PAUSE_CLICK_RE = re.compile(rb"\x1b\[<\d+;\d+;\d+M")


def pause(text="[Enter를 누르거나 클릭하면 돌아갑니다] "):
    """Wait for Enter or a mouse click on the plain terminal (between
    attaches, e.g. after a failure message)."""
    if not sys.stdin.isatty():
        try:
            input(text)
        except EOFError:
            pass
        return
    import termios
    import tty
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    # cbreak before the prompt shows (and without the default flush), so
    # a quick click is not thrown away.
    tty.setcbreak(fd, termios.TCSANOW)
    sys.stdout.write(text + "\x1b[?1000h\x1b[?1006h")
    sys.stdout.flush()
    buf = b""
    try:
        while True:
            chunk = os.read(fd, 64)
            if not chunk:
                break
            buf = (buf + chunk)[-64:]
            if b"\r" in buf or b"\n" in buf or PAUSE_CLICK_RE.search(buf):
                break
    except KeyboardInterrupt:
        pass
    finally:
        sys.stdout.write("\x1b[?1000l\x1b[?1006l\n")
        sys.stdout.flush()
        termios.tcsetattr(fd, termios.TCSANOW, saved)


# --------------------------------------------------------------- registry
def with_registry(fn):
    reg = registry_mod.Registry()
    with reg.locked():
        return fn(reg)


def get_session(reg, name):
    session = reg.find(name)
    if session is None:
        raise SystemExit("crow-cli: no session %r" % (name or "(last)"))
    return session


def pane_root(window, pane):
    meta = pane.get("meta", {})
    return meta.get("session_root") or window.get("meta", {}).get(
        "session_root")


def pane_status(window, pane):
    meta = pane.get("meta", {}) or window.get("meta", {})
    if meta.get("remote_host"):
        return "remote"
    root = pane_root(window, pane)
    code = daemon_mod.has_exited(pane["id"], root=root)
    if code is not None:
        return "exited(%d)" % code
    return "running" if daemon_mod.is_alive(pane["id"], root=root) \
        else "dead"


def spawn_pane(window, pane):
    meta = pane.get("meta", {}) or window.get("meta", {})
    if meta.get("remote_host"):
        return  # spawned on the server at reverse-agent creation time
    env = {"PROMPT_EOL_MARK": ""}
    # zsh's prompt_sp would otherwise stamp an inverse '%' whenever a
    # prompt follows output, and the mark survives as a stray line when
    # replay is rendered at a different width than it was recorded at.
    server_home = meta.get("server_home")
    if server_home:
        env["HOME"] = server_home
    daemon_mod.spawn(pane["id"], pane["cwd"], pane.get("command"),
                     root=pane_root(window, pane), env=env or None)


def pane_kind(window, pane):
    """"reverse" (an agent whose tools run here), "ssh" (a shell on a
    saved host) or "local"."""
    meta = pane.get("meta", {}) or window.get("meta", {})
    if meta.get("client_root") and meta.get("provider"):
        return "reverse"
    if meta.get("ssh_host"):
        return "ssh"
    return "local"


def pane_clone(window, pane, command=None):
    """(command, meta) for a new local-PTY pane next to `pane`: without
    an explicit command, an ssh pane's copy connects to the same host
    again; anything else runs `command` (None: a plain shell) here."""
    meta = dict(pane.get("meta", {}) or window.get("meta", {}))
    if command is None and pane_kind(window, pane) == "ssh":
        command = pane.get("command")
        if not command:
            try:
                command = ssh_command(host_record(
                    meta.get("ssh_host_name") or meta["ssh_host"],
                    registry_mod.load_registry()))
            except (SystemExit, ValueError, KeyError):
                command = None
        if command:
            return command, meta
    meta.pop("ssh_host", None)
    meta.pop("ssh_host_name", None)
    return command, meta


def spawn_window(window):
    for pane in registry_mod.window_panes(window):
        spawn_pane(window, pane)


def stop_pane(window, pane):
    meta = pane.get("meta", {}) or window.get("meta", {})
    if meta.get("remote_host"):
        remote_exec(remote_record(meta),
                    ["~/.crow-cli/bin/crow-session", "stop", pane["id"]],
                    check=False, timeout=15)
        return
    daemon_mod.stop(pane["id"], root=pane_root(window, pane))


def stop_window(window):
    for pane in registry_mod.window_panes(window):
        stop_pane(window, pane)


# ------------------------------------------------------------------- ssh
def find_host(reg, ref):
    for host in reg.data.get("hosts", []):
        if host["name"] == ref:
            return host
    return None


def host_record(ref, reg=None):
    """A saved host name -> its record; anything else is a raw address."""
    if isinstance(ref, dict):
        return ref
    if reg is not None:
        saved = find_host(reg, ref)
        if saved:
            return saved
    return {"name": ref, "address": ref, "port": None, "identity": None}


def remote_record(meta):
    """ssh target of a remote reverse window, with its saved port/key."""
    return {"name": meta.get("remote_host_name") or meta["remote_host"],
            "address": meta["remote_host"],
            "port": meta.get("remote_ssh_port"),
            "identity": meta.get("remote_identity")}


def ssh_args_for(record):
    record = host_record(record)
    args = ["ssh", "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"]
    if record.get("port"):
        args += ["-p", str(record["port"])]
    if record.get("identity"):
        args += ["-i", os.path.expanduser(record["identity"])]
    args.append(record["address"])
    return args


def ssh_base(host):
    return ssh_args_for(host)


def ssh_tunnel_args(record, forwards):
    """ssh -N with saved port/identity, for -R/-L tunnels."""
    record = host_record(record)
    args = ["ssh", "-N", "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=15", "-o", "ConnectTimeout=10"]
    if record.get("port"):
        args += ["-p", str(record["port"])]
    if record.get("identity"):
        args += ["-i", os.path.expanduser(record["identity"])]
    args += list(forwards)
    args.append(record["address"])
    return args


def _remote_quote(arg):
    """Quote one remote-shell word, keeping a leading ~/ expandable:
    shlex.quote('~/x') would freeze the tilde inside single quotes and
    the remote shell would look for a literal '~' directory."""
    if arg == "~":
        return "$HOME"
    if arg.startswith("~/"):
        return "$HOME/" + shlex.quote(arg[2:])
    return shlex.quote(arg)


def remote_exec(host, argv, check=True, timeout=30, stdin_data=None):
    command = " ".join(_remote_quote(a) for a in argv)
    # Never hand ssh the user's terminal: remote `crow-session attach`
    # stays attached until its stdin closes, so a tty stdin hangs here.
    stdin = {"input": stdin_data} if stdin_data is not None \
        else {"stdin": subprocess.DEVNULL}
    ssh = ssh_base(host)
    ssh[1:1] = master_options(host)  # no new login while crow has one
    return subprocess.run(ssh + [command], check=check,
                          timeout=timeout, capture_output=True, text=True,
                          **stdin)


def remote_install(host):
    """Copy the runtime to ~/.crow-cli on the server and build the daemon
    there with cc — Crow's PersistentTerminal.install shape, over ssh."""
    repo = os.path.dirname(ENTRY)
    remote_exec(host, ["mkdir", "-p", "~/.crow-cli/lib", "~/.crow-cli/bin"])
    tar = subprocess.Popen(["tar", "cf", "-", "-C", repo, "crow", "crowcli",
                            "src/crow-session.c"], stdout=subprocess.PIPE)
    subprocess.run(ssh_base(host) + ["tar xf - -C ~/.crow-cli/lib"],
                   stdin=tar.stdout, check=True)
    tar.wait()
    remote_exec(host, ["sh", "-c",
                       "cc -std=c11 -O2 \"$HOME/.crow-cli/lib/src/"
                       "crow-session.c\" -o \"$HOME/.crow-cli/bin/"
                       "crow-session.tmp\" && chmod 700 \"$HOME/.crow-cli/"
                       "bin/crow-session.tmp\" && mv \"$HOME/.crow-cli/bin/"
                       "crow-session.tmp\" \"$HOME/.crow-cli/bin/"
                       "crow-session\""], timeout=120)


def runtime_stamp():
    """A digest of the runtime remote_install copies: it changes whenever
    any of those files does."""
    repo = os.path.dirname(ENTRY)
    digest = hashlib.sha256()
    names = ["crow", os.path.join("src", "crow-session.c")] + sorted(
        os.path.join("crowcli", n)
        for n in os.listdir(os.path.join(repo, "crowcli"))
        if n.endswith(".py"))
    for name in names:
        digest.update(name.encode())
        with open(os.path.join(repo, name), "rb") as handle:
            digest.update(handle.read())
    return digest.hexdigest()[:16]


def ensure_runtime(host):
    """Install the runtime on the server unless it already has this very
    version. Every agent start goes through here (a new session, a folder
    change, another pane): an agent started on a stale copy keeps that
    copy's bugs for its whole life."""
    stamp = runtime_stamp()
    found = remote_exec(host, ["cat", "~/.crow-cli/lib/.stamp"],
                        check=False).stdout.strip()
    if found == stamp:
        return False
    remote_install(host)
    remote_exec(host, ["sh", "-c", "cat > \"$HOME/.crow-cli/lib/.stamp\""],
                stdin_data=stamp + "\n")
    return True


# ---------------------------------------------------------------- bridge
def bridge_state_path(root):
    digest = hashlib.sha256(
        tools_mod.canonical(root).encode()).hexdigest()[:16]
    base = os.path.join(registry_mod.home(), "bridges")
    os.makedirs(base, mode=0o700, exist_ok=True)
    return os.path.join(base, digest + ".json")


BRIDGE_LOCK = threading.Lock()  # one bridge per root, not one per thread


def ensure_bridge(root):
    """Start (or reuse) the client-side crow_client bridge for a root."""
    with BRIDGE_LOCK:
        path = bridge_state_path(root)
        if os.path.exists(path):
            try:
                with open(path) as fh:
                    state = json.load(fh)
                os.kill(state["pid"], 0)
                return state
            except (ValueError, KeyError, ProcessLookupError, PermissionError):
                pass
        token = secrets.token_hex(16)
        proc = subprocess.Popen(
            [sys.executable, ENTRY, "agent-bridge", "--root", root,
             "--token", token],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True, text=True)
        line = proc.stdout.readline()
        port = json.loads(line)["port"]
        state = {"pid": proc.pid, "port": port, "token": token,
                 "root": tools_mod.canonical(root)}
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(state, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return state


def any_bridge_alive():
    base = os.path.join(registry_mod.home(), "bridges")
    if not os.path.isdir(base):
        return False
    for name in os.listdir(base):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(base, name)) as fh:
                state = json.load(fh)
            os.kill(state["pid"], 0)
            return True
        except (ValueError, KeyError, OSError):
            continue
    return False


# ---------------------------------------------------------------- attach
def pick_session(reg):
    sessions = reg.data["sessions"]
    if not sessions:
        return None
    recent = reg.find()["name"]
    if len(sessions) == 1 or not sys.stdin.isatty():
        return recent
    for i, s in enumerate(sessions):
        print("%s%d) %s (%d windows, %s)" % (
            "*" if s["name"] == recent else " ", i, s["name"],
            len(s["windows"]), s["kind"]))
    try:
        choice = input("session [%s]: " % recent).strip()
    except EOFError:
        return recent
    if choice.isdigit() and int(choice) < len(sessions):
        return sessions[int(choice)]["name"]
    return choice or recent


def remote_socket_for(meta, pane_id):
    """The server-side PTY socket of a remote reverse pane."""
    return posixpath.join(posixpath.dirname(meta["remote_socket"]),
                          pane_id + ".sock")


def remote_exit_code(meta, pane_id):
    """Exit code a remote pane left on the server, or None when it is
    still running (or the server can't be asked right now)."""
    try:
        path = posixpath.join(posixpath.dirname(meta["remote_socket"]),
                              pane_id + ".exit")
        result = remote_exec(remote_record(meta), ["cat", path],
                             check=False, timeout=10)
        if result.returncode != 0:
            return None
        return int(result.stdout.strip() or "0")
    except (KeyError, ValueError, OSError, subprocess.SubprocessError):
        return None


def reverse_bridge_tunnels(session, detail=False):
    """{forward key: ssh -R args} for a reverse session's remote panes
    (with detail: (args, host record, bridge token))."""
    tunnels = {}
    for window in session["windows"]:
        for pane in registry_mod.window_panes(window):
            meta = pane.get("meta") or window.get("meta", {})
            if not meta.get("client_root") or not meta.get("remote_host") \
                    or not meta.get("bridge_remote_port"):
                continue
            try:
                bridge = ensure_bridge(meta["client_root"])
            except (OSError, ValueError, KeyError):
                continue
            record = remote_record(meta)
            args = ssh_tunnel_args(record, [
                "-R", "127.0.0.1:%d:127.0.0.1:%d"
                % (meta["bridge_remote_port"], bridge["port"])])
            tunnels[("bridge", record["address"], meta["bridge_remote_port"],
                     bridge["port"])] = \
                (args, record, bridge.get("token", "")) if detail else args
    return tunnels


# Guards the `forwards` map only. Never hold it while ssh connects: the
# screen thread takes it on every window or session switch.
FORWARD_LOCK = threading.RLock()
BRIDGE_WATCH = 10  # seconds between checks of the crow_client tunnels

# Run on the server when an ssh -R can't bind its port: a laptop that
# slept leaves the old sshd holding it until TCP gives up. A live bridge
# answers (or closes) at once; a stale sshd tries to reach the gone client
# and hangs. Only then is that sshd (the user's own) stopped.
STALE_PORT_SCRIPT = r"""
import json, os, socket, subprocess, sys
port, token = int(sys.argv[1]), sys.argv[2]
try:
    s = socket.create_connection(("127.0.0.1", port), timeout=3)
    s.settimeout(4)
    s.sendall((json.dumps({"crow_bridge_token": token}) + "\n").encode())
    s.recv(200)
    print("live"); sys.exit(0)
except socket.timeout:
    pass
except OSError:
    print("free"); sys.exit(0)
try:
    pids = subprocess.run(["lsof", "-nP", "-iTCP:%d" % port,
                           "-sTCP:LISTEN", "-t"], capture_output=True,
                          text=True).stdout.split()
except OSError:
    pids = []
for pid in pids:
    name = subprocess.run(["ps", "-o", "comm=", "-p", pid],
                          capture_output=True, text=True).stdout
    if "sshd" in name:
        try:
            os.kill(int(pid), 15); print("stopped", pid)
        except OSError:
            pass
"""


def clear_stale_remote_port(record, port, token):
    try:
        out = subprocess.run(
            ssh_base(record) + ["python3 - %d %s" % (port,
                                                    shlex.quote(token))],
            input=STALE_PORT_SCRIPT, capture_output=True, text=True,
            timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return out.strip()


# One ssh connection per server carries every tunnel crow keeps to it.
# A tunnel per pane meant two connections per reverse pane, and servers
# that cap connections per address (or penalise bursts) turned most of
# them away: "Connection reset". The master outlives crow (detach and
# re-attach, a new crow) so opening a session again needs no new login:
# a server that turns new logins away still shows what it already runs.
# Tunnels are added to it and cancelled with -O.
MASTERS = {}  # control socket path -> the master ssh process we started
MASTER_LOCK = threading.Lock()  # guards SERVERS
SERVERS = {}  # control_base -> Server
RETRY_STEPS = (10, 30, 60, 300)  # seconds of rest after the nth failure


class TunnelError(Exception):
    pass


class Server(object):
    """Login state of one server. `lock` is held while logging in, so an
    unreachable server only delays those who want that same server."""

    def __init__(self, address):
        self.address = address
        self.lock = threading.Lock()
        self.fails = 0
        self.failed_at = 0.0
        self.error = ""
        self.route = None  # our address towards it when it last failed

    def failed(self, error):
        self.fails += 1
        self.error = error
        self.route = route_to(self.address)
        self.failed_at = time.time()

    def resting(self):
        """It failed lately and the network is still the same: background
        retries wait. Opening a session never asks this."""
        if not self.fails:
            return False
        rest = RETRY_STEPS[min(self.fails, len(RETRY_STEPS)) - 1]
        return 0 <= time.time() - self.failed_at < rest and \
            route_to(self.address) == self.route


def server_for(address, options):
    with MASTER_LOCK:
        return SERVERS.setdefault(control_base(address, options),
                                  Server(address))


def route_to(address):
    """This computer's own address on the way to a server: it changes with
    the network or a VPN. Connecting a UDP socket sends nothing. A name
    only ssh knows (a config alias) falls back to the default route."""
    for host in (address.rsplit("@", 1)[-1], "192.0.2.1"):
        try:
            family, kind, proto, _name, target = socket.getaddrinfo(
                host, 22, type=socket.SOCK_DGRAM)[0]
            with socket.socket(family, kind, proto) as probe:
                probe.connect(target)
                return probe.getsockname()[0]
        except (OSError, UnicodeError):
            continue
    return None


def _tunnel_parts(args):
    """(ssh options, forward options, address) of ssh_tunnel_args."""
    options, forwards, index = [], [], 1
    while index < len(args) - 1:
        arg = args[index]
        if arg in ("-L", "-R"):
            forwards += [arg, args[index + 1]]
            index += 2
        elif arg in ("-p", "-i", "-o"):
            if not args[index + 1].startswith("ExitOnForwardFailure"):
                options += [arg, args[index + 1]]  # not for a master
            index += 2
        else:
            index += 1  # -N
    return options, forwards, args[-1]


def control_base(address, options):
    key = json.dumps([address, options], sort_keys=True).encode()
    return os.path.join(registry_mod.home(), "mux",
                        hashlib.sha1(key).hexdigest()[:12])


def _socket_dead(path):
    """Nothing listens on this control socket (a master killed without
    cleaning up): safe to remove. A busy master doesn't count."""
    import socket as socket_mod
    probe = socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM)
    probe.settimeout(1)
    try:
        probe.connect(path)
        return False
    except ConnectionRefusedError:
        return True
    except OSError:
        return False
    finally:
        probe.close()


def master_alive(path, address):
    """A master answers on its control socket (ours or an earlier
    crow's)."""
    proc = MASTERS.get(path)
    if proc is not None:
        return proc.poll() is None and os.path.exists(path)
    if not os.path.exists(path):
        return False
    for _attempt in (0, 1):  # a busy master may miss one check
        try:
            if subprocess.run(
                    ["ssh", "-S", path, "-O", "check", address],
                    stdin=subprocess.DEVNULL, capture_output=True,
                    timeout=5).returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    return False


def find_master(address, options):
    """The control socket of a live master to the server, ours or one an
    earlier crow left, or None."""
    base = control_base(address, options)
    paths = sorted(glob.glob(base + "-*"), key=lambda p: -os.path.getmtime(p)
                   if os.path.exists(p) else 0)
    for path in [p for p in list(MASTERS) if p.startswith(base + "-")] + paths:
        if master_alive(path, address):
            return path
        if path not in MASTERS and os.path.exists(path) and \
                _socket_dead(path):
            try:
                os.unlink(path)
            except OSError:
                pass
    return None


def ensure_master(address, options):
    """The control socket of a live master connection to the server,
    opened if needed. Raises TunnelError with ssh's reason. Each master
    gets a socket of its own: a master shares no path with the one it
    replaces, which removes its socket when it finally exits."""
    server = server_for(address, options)
    asked = time.time()
    with server.lock:
        found = find_master(address, options)
        if found:
            server.fails = 0
            return found
        if server.fails and server.failed_at >= asked:
            # Someone else's attempt failed while we waited for it.
            raise TunnelError(server.error)
        try:
            path = _start_master(address, options)
        except TunnelError as error:
            server.failed(str(error))
            raise
        server.fails = 0
        return path


def _start_master(address, options):
    base = control_base(address, options)
    for stale, proc in list(MASTERS.items()):
        if stale.startswith(base + "-"):
            proc.terminate()
            MASTERS.pop(stale, None)
    path = "%s-%s" % (base, secrets.token_hex(3))
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    errors = tempfile.TemporaryFile()
    proc = subprocess.Popen(
        ["ssh", "-N", "-M", "-S", path, "-o", "ControlPersist=no",
         "-o", "ServerAliveCountMax=3"] + options + [address],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=errors, start_new_session=True)  # outlives crow
    proc.crow_errors = errors
    MASTERS[path] = proc
    deadline = time.time() + 15
    while time.time() < deadline:
        if proc.poll() is not None:
            MASTERS.pop(path, None)
            raise TunnelError(tunnel_error(proc) or "ssh 연결 실패")
        if os.path.exists(path):  # made once the login is done
            return path
        time.sleep(0.05)
    proc.terminate()
    MASTERS.pop(path, None)
    raise TunnelError("ssh 연결 시간 초과")


def stop_masters():
    """End the masters this crow started (tests; crow itself keeps them
    for the next attach)."""
    for path, proc in list(MASTERS.items()):
        proc.terminate()
        MASTERS.pop(path, None)


def master_options(host):
    """ssh options that reuse crow's open connection to `host`, if any
    (a quick command then needs no new login); none otherwise."""
    record = host_record(host)
    options = _tunnel_parts(ssh_tunnel_args(record, []))[0]
    path = find_master(record["address"], options)
    if not path:
        return []
    return ["-o", "ControlPath=" + path, "-o", "ControlMaster=no"]


class Tunnel(object):
    """One -L/-R forward carried by a master connection. Looks like the
    process a tunnel used to be: poll() is None while it is up."""

    def __init__(self, address, path, forward, master, errors, ok):
        self.address, self.path, self.forward = address, path, forward
        self.master, self.crow_errors, self.ok = master, errors, ok
        self.crow_started = time.time()
        self.cancelled = False

    _checked = (0.0, True)  # (when, alive) for a master we didn't start

    def poll(self):
        if not self.ok or self.cancelled:
            return 255
        if self.master is not None:
            code = self.master.poll()
            return None if code is None else (code or 255)
        when, alive = self._checked
        if time.time() - when > 3:  # polled often: ask now and then
            alive = master_alive(self.path, self.address)
            self._checked = (time.time(), alive)
        return None if alive else 255

    def terminate(self):
        if self.ok and not self.cancelled and self.poll() is None:
            try:
                subprocess.run(["ssh", "-S", self.path, "-O", "cancel"]
                               + self.forward + [self.address],
                               stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass
        self.cancelled = True

    def wait(self, timeout=None):
        return self.poll()


def open_tunnel(args):
    """Add the -L/-R forward of ssh_tunnel_args `args` to the master
    connection of its server (opening that if needed)."""
    options, forward, address = _tunnel_parts(args)
    # ssh's complaints go to a small temp file, so a failure can say why.
    errors = tempfile.TemporaryFile()
    try:
        path = ensure_master(address, options)
    except TunnelError as error:
        errors.write(str(error).encode())
        return Tunnel(address, None, forward, None, errors, False)
    for attempt in (0, 1):
        try:
            done = subprocess.run(
                ["ssh", "-S", path, "-O", "forward"] + forward + [address],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as error:
            errors.write(str(error).encode())
            return Tunnel(address, path, forward, MASTERS.get(path),
                          errors, False)
        if done.returncode == 0:
            return Tunnel(address, path, forward, MASTERS.get(path), errors,
                          True)
        if attempt == 0:
            # A forward this master still holds (a cancel that never
            # arrived): drop it and ask again.
            subprocess.run(["ssh", "-S", path, "-O", "cancel"] + forward
                           + [address], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=5)
    errors.write(done.stderr or b"")
    return Tunnel(address, path, forward, MASTERS.get(path), errors, False)


def tunnel_error(proc):
    """The last line ssh wrote before it exited, if any."""
    errors = getattr(proc, "crow_errors", None)
    if errors is None:
        return ""
    try:
        errors.seek(0)
        lines = errors.read().decode(errors="replace").strip().splitlines()
    except (OSError, ValueError):
        return ""
    return lines[-1][:160] if lines else ""


def _running(proc):
    return proc is not None and proc.poll() is None


def keep_bridge_tunnels(forwards, skip=None, stop=None):
    """(Re)open the crow_client tunnel of every reverse session: a sleep,
    a network change or a session nobody is viewing must not leave an
    agent without its tools. A tunnel that dies right after starting
    couldn't bind its server port; a stale one is cleared for the next
    try. Runs on the watcher thread: connecting can take long, so it
    happens outside FORWARD_LOCK."""
    wanted = {}
    for session in registry_mod.load_registry().data["sessions"]:
        if session["kind"].startswith("reverse") and session["name"] != skip:
            wanted.update(reverse_bridge_tunnels(session, detail=True))
    if skip is None:
        with FORWARD_LOCK:  # dead ones no session needs any more
            for key in list(forwards):
                if key[0] == "bridge" and key not in wanted and \
                        not _running(forwards[key]):
                    del forwards[key]
    for key, (args, record, token) in wanted.items():
        if stop is not None and stop.is_set():
            return
        with FORWARD_LOCK:
            proc = forwards.get(key)
            if _running(proc):
                continue
        options, _forward, address = _tunnel_parts(args)
        if server_for(address, options).resting():
            continue
        # path None: the login itself failed, so no port is held there
        if proc is not None and getattr(proc, "path", "") is not None and \
                time.time() - getattr(proc, "crow_started", 0) < 5:
            clear_stale_remote_port(record, key[2], token)
        tunnel = open_tunnel(args)
        with FORWARD_LOCK:
            # The screen thread may have opened the same one meanwhile.
            if not _running(forwards.get(key)):
                forwards[key] = tunnel


def watch_bridge_tunnels(forwards, stop, wake):
    """Check the tunnels every BRIDGE_WATCH seconds, or at once when
    `wake` is set."""
    while not stop.is_set():
        wake.wait(BRIDGE_WATCH)
        wake.clear()
        if stop.is_set():
            return
        try:
            keep_bridge_tunnels(forwards, stop=stop)
        except Exception:  # never take the attached client down
            pass


def reverse_tunnel_state(session, forwards):
    """'up' when every bridge tunnel of the session runs, 'down' when one
    was opened and died, None when none was opened yet."""
    forwards = dict(forwards)  # the watcher thread changes it
    keys = [k for k in forwards if k[0] == "bridge"]
    mine = []
    for window in session["windows"]:
        for pane in registry_mod.window_panes(window):
            meta = pane.get("meta") or window.get("meta", {})
            if meta.get("remote_host") and meta.get("bridge_remote_port"):
                address = remote_record(meta)["address"]
                mine += [k for k in keys if k[1] == address and
                         k[2] == meta["bridge_remote_port"]]
    if not mine:
        return None
    return "up" if all(forwards[k].poll() is None for k in mine) else "down"


def ensure_reverse_forwards(reg, session, forwards):
    """Keep the ssh tunnels reverse sessions need open across re-attaches:
    one -R per remote bridge port (agents reach the client's crow_client
    tools through it) and one -L per remote pane's PTY socket, for every
    pane of every window, so splits, zoom and window switches reuse live
    connections. `forwards` maps a key to its ssh process and is updated
    in place; tunnels of panes that no longer exist are closed.

    Only this session's tunnels are waited for. Those of the other reverse
    sessions are the watcher's (keep_bridge_tunnels): a server that can't
    be reached must not hold up a switch to a session that doesn't use
    it."""
    live = set(pane["id"] for item in reg.data["sessions"]
               for win in item["windows"]
               for pane in registry_mod.window_panes(win))
    with FORWARD_LOCK:
        gone = [forwards.pop(key) for key in list(forwards)
                if key[0] == "pane" and (key[1] not in live or
                                         not _running(forwards[key]))]
    for proc in gone:
        proc.terminate()
    if not session["kind"].startswith("reverse"):
        return forwards
    forward_dir = os.path.join(registry_mod.home(), "forwards")
    wanted = {}
    for window in session["windows"]:
        for pane in registry_mod.window_panes(window):
            meta = pane.get("meta") or window.get("meta", {})
            if not meta.get("client_root"):
                continue  # a plain local pane (e.g. an editor)
            bridge = ensure_bridge(meta["client_root"])
            if not meta.get("remote_host"):
                continue
            record = remote_record(meta)
            wanted[("bridge", record["address"], meta["bridge_remote_port"],
                    bridge["port"])] = (ssh_tunnel_args(record, [
                        "-R", "127.0.0.1:%d:127.0.0.1:%d"
                        % (meta["bridge_remote_port"], bridge["port"])]),
                        None)
            local_sock = os.path.join(forward_dir, pane["id"] + ".sock")
            wanted[("pane", pane["id"])] = (ssh_tunnel_args(record, [
                "-L", "%s:%s" % (local_sock,
                                 remote_socket_for(meta, pane["id"]))]),
                local_sock)
            window["meta"]["session_root"] = forward_dir
            if pane.get("meta", {}).get("remote_host"):
                pane["meta"]["session_root"] = forward_dir
    started = []
    for key, (args, local_sock) in wanted.items():
        with FORWARD_LOCK:
            if _running(forwards.get(key)):
                continue
        if local_sock:
            os.makedirs(forward_dir, mode=0o700, exist_ok=True)
            if os.path.exists(local_sock):
                os.unlink(local_sock)
        tunnel = open_tunnel(args)
        with FORWARD_LOCK:
            forwards[key] = tunnel
        if local_sock:
            started.append((key, args, local_sock))
    deadline = time.time() + 15
    for key, args, local_sock in started:
        tries = 1
        while time.time() < deadline and not os.path.exists(local_sock):
            proc = forwards[key]
            if proc.poll() is not None:
                # Many ssh connections opened at once can be turned away
                # by the server (sshd MaxStartups): try again before
                # calling the session broken.
                if tries >= 3:
                    why = tunnel_error(proc)
                    raise SystemExit("crow-cli: ssh 소켓 포워드 실패%s — "
                                     "호스트 연결 상태를 확인하세요"
                                     % (" (%s)" % why if why else ""))
                tries += 1
                time.sleep(0.5 * tries)
                tunnel = open_tunnel(args)
                with FORWARD_LOCK:
                    forwards[key] = tunnel
            time.sleep(0.05)
    return forwards


def image_target(pane_meta, window_meta):
    """Where a Ctrl-V clipboard image goes for this pane: the server of a
    remote reverse agent or ssh session. Local panes get None, so their
    programs (claude, codex…) read the Mac clipboard themselves."""
    meta = pane_meta or window_meta
    if meta.get("remote_host"):
        record = remote_record(meta)
    elif meta.get("ssh_host"):
        record = host_record(meta.get("ssh_host_name") or meta["ssh_host"],
                             registry_mod.load_registry())
    else:
        return None
    args = ssh_args_for(record)
    return lambda data: clipimage.upload(args[:1] + ["-o", "BatchMode=yes"]
                                         + args[1:], data)


def session_where(session, meta):
    """Where a session runs, for its menu: {"host": (name, address) or
    None for this computer, "provider", "folder"} (keys only when known)."""
    first = session["windows"][0].get("meta", {}) if session["windows"] \
        else {}
    kind = session["kind"]
    where = {}
    if kind.startswith("reverse"):
        where["provider"] = meta.get("provider") or first.get("provider")
        where["folder"] = meta.get("client_root") or first.get("client_root")
        address = meta.get("remote_host") or first.get("remote_host")
        name = meta.get("remote_host_name") or first.get("remote_host_name")
        where["host"] = (name or address, address) if address else None
    elif kind == "ssh":
        address = first.get("ssh_host")
        name = first.get("ssh_host_name")
        where["host"] = (name or address, address) if address else None
    return dict((k, v) for k, v in where.items() if v or k == "host")


def run_attach(name):
    forwards = {}
    unreachable = set()  # sessions whose tunnels just failed to open
    failed_at = {}  # session -> when it last failed to open (sidebar ✗)
    last_good = [None]  # the session last attached
    remote_drops = 0
    notice = {"text": None}  # last failure, shown in the sidebar
    fallbacks = [0]  # in a row; a fresh local session failing too = give up
    watch_stop, watch_wake = threading.Event(), threading.Event()
    threading.Thread(target=watch_bridge_tunnels,
                     args=(forwards, watch_stop, watch_wake), daemon=True).start()
    first = [True]

    def fall_back(broken, why):
        """A session that can't be opened is left alone (for a later
        retry or deletion) and crow opens the most recent one that works,
        or a fresh local session when none does."""
        fallbacks[0] += 1
        back = last_good[0]
        if broken and back and back != broken and Client._term_active \
                and fallbacks[0] <= 3:
            # A switch from a working session: stay on it. The failure is
            # one red line in its closing rule and a ✗ on the session.
            unreachable.add(broken)
            failed_at[broken] = time.time()
            text = str(why).replace("crow-cli: ", "").split(" — ")[0]
            notice["text"] = "%s 연결 실패: %s" % (broken, text[:60])
            return back  # its tunnels are still open: no new wait
        with FORWARD_LOCK:
            for proc in forwards.values():
                proc.terminate()
            forwards.clear()
        if fallbacks[0] > 3:
            Client.leave_terminal()
            raise SystemExit("crow-cli: 세션을 열 수 없습니다: %s" % why)
        if broken:
            unreachable.add(broken)
            # Said once on the plain terminal; the next session opens
            # clean, with no notice left on screen.
            Client.leave_terminal()
            eprint("crow-cli: ✗ %s 열기 실패: %s" % (broken, why))
            try:
                pause()
            except EOFError:
                pass
        return other_session(unreachable) or with_registry(
            lambda reg: new_local_session(reg, os.getcwd()))

    try:
        while True:
            reg = registry_mod.load_registry()
            session = reg.find(name) if name else reg.find()
            if session is None:
                if name and first[0]:  # `crow attach -t typo`
                    eprint("crow-cli: no session named %s" % name)
                    return 1
                name = fall_back(name, "세션이 없습니다")
                continue
            first[0] = False
            name = session["name"]
            window = registry_mod.Registry.active_window(session)
            if window is None:
                name = fall_back(name, "윈도우가 없습니다")
                continue
            if session["kind"] == "ssh" or any(
                    (p.get("meta") or w.get("meta", {})).get("remote_host")
                    for w in session["windows"]
                    for p in registry_mod.window_panes(w)):
                Client.show_connecting(name)  # tunnels can take a while
            try:
                spawn_window(window)
                ensure_reverse_forwards(reg, session, forwards)
                watch_wake.set()  # the other sessions' tunnels, meanwhile
            except SystemExit as error:
                # This session's server can't be reached right now. Don't
                # quit crow over it: keep the session for a later retry and
                # open one that works (a fresh local one if none does).
                name = fall_back(name, error.code or "연결 실패")
                continue
            except (OSError, subprocess.SubprocessError, ValueError,
                    KeyError) as error:
                name = fall_back(name, error)
                continue
            unreachable.clear()
            failed_at.pop(name, None)
            last_good[0] = name

            def mark_attached(reg):
                found = reg.find(name)
                if found:
                    found["last_attached"] = time.time()
            with_registry(mark_attached)

            def status_text(session=session, current=window):
                meta = current.get("meta", {})
                where = session_where(session, meta)
                kind = session["kind"]
                if kind.startswith("reverse"):
                    detail = "%s @ %s" % (
                        where.get("provider") or "reverse",
                        "로컬 샌드박스" if kind.endswith("-local") else
                        (where.get("host") or ("?",))[0])
                elif where.get("host"):
                    detail = "ssh @ %s" % where["host"][0]
                else:
                    detail = kind
                return " %s · %s " % (session["name"], detail)

            def window_tabs(session=session, current=window):
                return [(w["name"], w["id"] == current["id"])
                        for w in session["windows"]]

            def explorer_root(pane_id, window=window):
                pane = registry_mod.pane_by_id(window, pane_id) or \
                    registry_mod.active_pane(window)
                meta = pane.get("meta", {}) or window.get("meta", {})
                if meta.get("client_root"):
                    return meta["client_root"]
                return daemon_mod.info(pane["id"],
                                       root=pane_root(window, pane)) \
                    or pane["cwd"]

            def session_messages(target):
                found = registry_mod.load_registry().find(target)
                return messages_mod.session_log(found) if found else []

            def reverse_data():
                fresh = registry_mod.load_registry()
                hosts = sorted(fresh.data.get("hosts", []),
                               key=lambda h: h.get("last_used") or 0,
                               reverse=True)
                return {"hosts": hosts}

            def sidebar_data(current=name):
                fresh = registry_mod.load_registry()
                sessions = []
                for item in fresh.data["sessions"]:
                    panes = registry_mod.window_panes(
                        registry_mod.Registry.active_window(item)
                        or item["windows"][0]) if item["windows"] else []
                    meta = {}
                    if panes:
                        meta = panes[0].get("meta", {}) or \
                            item["windows"][0].get("meta", {})
                    alive = any(
                        daemon_mod.is_alive(
                            pane["id"],
                            root=pane_root(item["windows"][0], pane))
                        for pane in panes) if panes else False
                    if item["kind"].startswith("reverse"):
                        if meta.get("remote_host"):
                            state = reverse_tunnel_state(item, forwards)
                            if item["name"] == current:
                                ids = set(
                                    p["id"] for w in item["windows"]
                                    for p in registry_mod.window_panes(w))
                                tunnel_dead = state == "down" or any(
                                    proc.poll() is not None
                                    for key, proc in dict(forwards).items()
                                    if key[0] == "pane" and key[1] in ids)
                                state = "down" if tunnel_dead else "up"
                            status = {"up": "연결됨",
                                      "down": "연결 끊김"}.get(
                                          state, "재접속 대기")
                        elif not alive:
                            status = "종료"
                        elif any_bridge_alive():
                            status = "연결됨"
                        else:
                            status = "브리지 끊김"
                    else:
                        status = "실행 중" if alive else "종료"
                    if time.time() - failed_at.get(item["name"], 0) < 300:
                        status = "연결 실패"
                    agents = messages_mod.agents_of(item) \
                        if item["kind"].startswith("reverse") else []
                    sessions.append(dict(
                        session_where(item, meta),
                        name=item["name"], kind=item["kind"],
                        status=status, current=item["name"] == current,
                        agents=len(agents),
                        unread=messages_mod.unread_count(item)
                        if agents else 0))
                hosts = []
                for host in fresh.data.get("hosts", []):
                    ssh_name = ssh_session_name(host)
                    found = fresh.find(ssh_name)
                    hosts.append(dict(host, ssh_session=ssh_name)
                                 if found and found["kind"] == "ssh"
                                 else host)
                return {"sessions": sessions,
                        "hosts": hosts,
                        "keys": key_entries(fresh, fingerprints=False)}

            def delete_key(key, files):
                try:
                    _key, deleted = remove_key(key["name"], files)
                except ValueError as error:
                    return str(error)
                return "%s: %s" % (key["name"], "파일까지 삭제함" if deleted
                                   else "등록 해제함")

            def save_layout(window_id, layout, current=name):
                def save(reg):
                    found = reg.find(current)
                    for win in (found or {}).get("windows", []):
                        if win["id"] == window_id:
                            win["layout"] = layout
                with_registry(save)

            client = Client(object(), status_provider=status_text,
                            layout_saver=save_layout,
                            history_provider=reverse_history,
                            explorer_root_provider=explorer_root,
                            reverse_data_provider=reverse_data,
                            sidebar_data_provider=sidebar_data,
                            notice_provider=lambda: notice["text"],
                            messages_provider=session_messages,
                            windows_provider=window_tabs,
                            host_form={"keys": host_form_keys,
                                       "derive": derive_host_name,
                                       "save": host_form_save,
                                       "delete": host_form_delete},
                            image_target=image_target,
                            key_actions={"list": key_entries,
                                         "copy": copy_public_key,
                                         "delete": delete_key})
            try:
                result = client.attach(name, window, others=[
                    w for w in session["windows"]
                    if w["id"] != window["id"]])
            except (OSError, ValueError, KeyError, IndexError,
                    TypeError) as error:
                # a broken session (bad layout, dead socket…) must not
                # take crow down with it
                Client.leave_terminal()
                outtrace_note("attach failed: %r" % (error,))
                name = fall_back(name, error)
                continue
            fallbacks[0] = 0

            def save_active_pane(reg, pane_id=client.last_active_pane_id):
                found = reg.find(name)
                if not found:
                    return
                win = registry_mod.Registry.active_window(found)
                if win and pane_id:
                    panes = registry_mod.window_panes(win)
                    for i, pane in enumerate(panes):
                        if pane["id"] == pane_id:
                            win["active_pane"] = i
            with_registry(save_active_pane)
            if result.action != "dead":
                remote_drops = 0

            if result.action == "detach":
                print("\n[crow-cli] detached from %s:%s (still running)"
                      % (name, window["name"]))
                return 0
            if result.action == "dead":
                pane_id, code = result.arg if isinstance(result.arg, tuple) \
                    else (window["id"], result.arg)
                dead_pane = registry_mod.pane_by_id(window, pane_id) or {}
                dead_meta = dead_pane.get("meta") or window.get("meta", {})
                if code is None and dead_meta.get("remote_host"):
                    # The agent itself may have quit (its exit marker is
                    # on the server); then it's an ordinary pane exit.
                    code = remote_exit_code(dead_meta, pane_id)
                if code is None and dead_meta.get("remote_host"):
                    # Only the ssh forward dropped; the agent still runs
                    # on the server, so keep the session for re-attach.
                    # Re-attached at once: nothing to report unless it
                    # keeps failing (below).
                    remote_drops += 1
                    # A half-dead tunnel can outlive the drop; reopen all.
                    with FORWARD_LOCK:
                        for proc in forwards.values():
                            proc.terminate()
                        forwards.clear()
                    if remote_drops < 3:
                        time.sleep(1)
                        continue
                    # The agent is still on the server; leave the session
                    # for a later re-attach and carry on in one that works.
                    remote_drops = 0
                    notice["text"] = "원격 연결 끊김: %s" % name
                    unreachable.add(name)
                    name = other_session(unreachable) or with_registry(
                        lambda reg: new_local_session(reg, os.getcwd()))
                    continue
                print("\n[crow-cli] pane exited (code %s)" % (code,))

                def drop(reg):
                    found = reg.find(name)
                    if not found:
                        return
                    win = registry_mod.Registry.active_window(found)
                    if not win:
                        return
                    reg.remove_pane(win, pane_id)
                    if not win["panes"]:
                        reg.remove_window(found, win["id"])
                    if not found["windows"]:
                        reg.remove_session(name)
                with_registry(drop)
                reg = registry_mod.load_registry()
                if reg.find(name) is None:
                    # The session's last program ended: move on to another
                    # session rather than leaving crow.
                    if other_session(name):
                        name = other_session(name)
                        continue
                    return int(code or 0) if code else 0
                continue
            if result.action == "open-file":
                path = result.arg
                editor = os.environ.get("EDITOR") or "vi"

                def open_file(reg, path=path, editor=editor):
                    found = reg.find(name)
                    win = registry_mod.Registry.active_window(found)
                    target = registry_mod.active_pane(win)
                    # In a reverse session the file is on this client, so
                    # the editor is a plain local pane, not another agent.
                    meta = {"session_root": daemon_mod.runtime_root()} \
                        if found["kind"].startswith("reverse") \
                        else dict(target.get("meta", {}))
                    pane = reg.add_pane(
                        win, cwd=os.path.dirname(path),
                        command="%s %s" % (editor, shlex.quote(path)),
                        direction="v", target_id=target["id"], meta=meta)
                    spawn_pane(win, pane)
                with_registry(open_file)
                continue
            if result.action == "switch-session":
                name = result.arg
                continue
            if result.action == "ssh-connect":
                record = host_record(result.arg)
                name = with_registry(
                    lambda reg: ensure_ssh_session(reg, record))
                continue
            if result.action == "new-session":
                name = with_registry(
                    lambda reg: new_local_session(reg, result.arg))
                continue
            if result.action == "host-disconnect":
                closed = disconnect_host(host_record(result.arg))
                if closed == name:
                    name = other_session(name)
                    if name is None:
                        print("\n[crow-cli] %s 연결을 끊었습니다" % closed)
                        return 0
                continue
            if result.action == "host-check":
                record = host_record(result.arg)
                print("[crow-cli] 키·연결 확인: %s" % record["address"])
                check_host(record)
                try:
                    pause()
                except EOFError:
                    pass
                continue
            if result.action in ("key-generate", "key-rename"):
                key_screen(result.action, result.arg, notice)
                continue
            if result.action == "reverse-start":
                payload = result.arg
                existing = None if payload.get("session_id") else \
                    find_reverse_session(
                        registry_mod.load_registry(), payload["provider"],
                        payload["client_root"], payload["host"],
                        payload["local"])
                if existing:
                    name = existing
                    continue
                print("[crow-cli] 리버스 에이전트 시작 중… (호스트: %s, "
                      "작업 폴더: %s)"
                      % ("로컬 샌드박스" if payload["local"] else
                         (payload["host"] or {}).get("address", "?"),
                         payload["client_root"]))
                try:
                    name = launch_reverse_agent(
                        payload["provider"], payload["client_root"],
                        host_ref=payload["host"], local=payload["local"],
                        session_id=payload.get("session_id"))
                    notice["text"] = None
                except (SystemExit, subprocess.SubprocessError, OSError,
                        ValueError) as error:
                    detail = error.code if isinstance(error, SystemExit) \
                        else str(error)
                    # Shown here, on the plain terminal, until Enter;
                    # the screen comes back clean, with no notice.
                    eprint("crow-cli: ✗ 리버스 시작 실패: %s" % detail)
                    try:
                        pause()
                    except EOFError:
                        pass
                continue
            if result.action in ("reverse-folder", "reverse-provider"):
                pane_id, value = result.arg
                change = {"client_root": value} \
                    if result.action == "reverse-folder" \
                    else {"provider": value}
                Client.leave_terminal()
                if result.action == "reverse-folder":
                    print("[crow-cli] 작업 폴더를 %s(으)로 바꿔 리버스 에이전트를 "
                          "새 대화로 다시 시작 중…" % value)
                else:
                    print("[crow-cli] 에이전트를 %s(으)로 바꿔 새 대화로 "
                          "다시 시작 중…" % value)

                def move(reg, pane_id=pane_id, change=change):
                    found = reg.find(name)
                    win = registry_mod.Registry.active_window(found)
                    return change_reverse_folder(reg, win, pane_id, **change)
                try:
                    with_registry(move)
                    notice["text"] = None
                except (SystemExit, subprocess.SubprocessError, OSError,
                        ValueError, KeyError) as error:
                    detail = error.code if isinstance(error, SystemExit) \
                        else str(error)
                    # Shown here, on the plain terminal, until Enter;
                    # the screen comes back clean, with no notice.
                    eprint("crow-cli: ✗ %s 변경 실패: %s" % (
                        "폴더" if "client_root" in change else "에이전트",
                        detail))
                    try:
                        pause()
                    except EOFError:
                        pass
                continue
            # What a new pane / window runs follows the pane it comes
            # from (the one right-clicked, else the focused one): another
            # instance of a reverse agent, ssh to the same host, or a
            # local shell — whatever kind of session it sits in.
            split_from = None
            if result.action in ("split-v", "split-h", "new"):
                split_from = (registry_mod.pane_by_id(window, result.arg)
                              if isinstance(result.arg, str) else None) \
                    or registry_mod.active_pane(window)
            split_kind = pane_kind(window, split_from) if split_from \
                else None
            if split_kind == "reverse":
                direction = {"split-v": "v", "split-h": "h"}.get(
                    result.action)
                Client.leave_terminal()
                print("[crow-cli] 새 %s에 리버스 에이전트(%s) 시작 중…"
                      % ("pane" if direction else "창",
                         window.get("meta", {}).get("provider", "?")))

                def add(reg, direction=direction, from_id=split_from["id"]):
                    found = reg.find(name)
                    win = registry_mod.Registry.active_window(found)
                    add_reverse_pane(reg, found, win,
                                     registry_mod.pane_by_id(win, from_id)
                                     or registry_mod.active_pane(win),
                                     direction)
                try:
                    with_registry(add)
                    notice["text"] = None
                except (SystemExit, subprocess.SubprocessError, OSError,
                        ValueError, KeyError) as error:
                    detail = error.code if isinstance(error, SystemExit) \
                        else str(error)
                    # Shown here, on the plain terminal, until Enter;
                    # the screen comes back clean, with no notice.
                    eprint("crow-cli: ✗ 리버스 pane 시작 실패: %s" % detail)
                    try:
                        pause()
                    except EOFError:
                        pass
                continue
            if result.action in ("split-v", "split-h"):
                direction = "v" if result.action == "split-v" else "h"
                cwd = daemon_mod.info(
                    split_from["id"],
                    root=pane_root(window, split_from)) or split_from["cwd"]

                def split(reg, direction=direction, cwd=cwd,
                          from_id=split_from["id"]):
                    found = reg.find(name)
                    win = registry_mod.Registry.active_window(found)
                    target = registry_mod.pane_by_id(win, from_id) or \
                        registry_mod.active_pane(win)
                    command, meta = pane_clone(win, target)
                    pane = reg.add_pane(win, cwd=cwd, direction=direction,
                                        target_id=target["id"],
                                        command=command, meta=meta)
                    spawn_pane(win, pane)
                with_registry(split)
                continue
            if result.action == "zoom":
                def zoom(reg):
                    found = reg.find(name)
                    win = registry_mod.Registry.active_window(found)
                    active = registry_mod.active_pane(win)
                    win["zoomed"] = None if win.get("zoomed") else \
                        (active["id"] if active else None)
                with_registry(zoom)
                continue
            if result.action == "switch":
                def move(reg):
                    found = reg.find(name)
                    if not found or not found["windows"]:
                        return
                    if isinstance(result.arg, tuple):
                        found["active"] = result.arg[1] % len(found["windows"])
                    else:
                        found["active"] = (found.get("active", 0)
                                           + result.arg) % len(found["windows"])
                with_registry(move)
                continue
            if result.action == "new":
                cwd = daemon_mod.info(
                    split_from["id"],
                    root=pane_root(window, split_from)) or split_from["cwd"]
                command, meta = pane_clone(window, split_from)
                if split_kind != "ssh":
                    meta = None  # a plain shell window, as always

                def create(reg, command=command, meta=meta):
                    found = reg.find(name)
                    win = reg.add_window(found, cwd=cwd, command=command,
                                         meta=meta)
                    spawn_window(win)
                with_registry(create)
                continue
            if result.action in ("rename-window", "rename-session"):
                # The UI's rename popup passes the new name (sessions:
                # (old, new)); without one, ask on the plain terminal.
                old_name, new_name = name, result.arg
                win_index = None  # rename-window: None = the shown one
                if isinstance(new_name, tuple):
                    if result.action == "rename-window":
                        win_index, new_name = new_name
                    else:
                        old_name, new_name = new_name
                if not new_name:
                    Client.leave_terminal()
                    try:
                        new_name = input("new name: ").strip()
                    except EOFError:
                        new_name = ""
                try:
                    if new_name:
                        registry_mod.validate_name(new_name)

                        def rename(reg, old_name=old_name,
                                   new_name=new_name, win_index=win_index):
                            found = reg.find(old_name)
                            if found is None:
                                return
                            if result.action == "rename-window":
                                win = registry_mod.Registry.active_window(
                                    found) if win_index is None else \
                                    found["windows"][win_index]
                                win["name"] = new_name
                                return
                            if reg.find(new_name):
                                raise ValueError("이미 있는 세션 이름: %s"
                                                 % new_name)
                            found["name"] = new_name
                        with_registry(rename)
                        if result.action == "rename-session" and \
                                old_name == name:
                            name = new_name
                except ValueError as error:
                    notice["text"] = "이름 바꾸기 실패: %s" % error
                continue
            if result.action == "move-pane":
                pane_id, index = result.arg

                def move_pane(reg, pane_id=pane_id, index=index):
                    found = reg.find(name)
                    if found is None:
                        return
                    target = found["windows"][index] \
                        if index is not None and \
                        0 <= index < len(found["windows"]) else None
                    if index is not None and target is None:
                        return
                    reg.move_pane(found, pane_id, target)
                try:
                    with_registry(move_pane)
                except (ValueError, KeyError) as error:
                    notice["text"] = "pane 옮기기 실패: %s" % error
                continue
            if result.action == "kill-window":
                index = result.arg
                found = registry_mod.load_registry().find(name)
                if found and 0 <= index < len(found["windows"]):
                    doomed = found["windows"][index]
                    stop_window(doomed)

                    def drop_window(reg, wid=doomed["id"]):
                        session = reg.find(name)
                        if session is None:
                            return
                        ids = [w["id"] for w in session["windows"]]
                        if wid not in ids:
                            return
                        # keep the shown window shown
                        if ids.index(wid) < session.get("active", 0):
                            session["active"] -= 1
                        reg.remove_window(session, wid)
                        if not session["windows"]:
                            reg.remove_session(name)
                    with_registry(drop_window)
                if registry_mod.load_registry().find(name) is None:
                    closed, name = name, other_session(name)
                    if name is None:
                        Client.leave_terminal()
                        print("[crow-cli] %s의 마지막 윈도우를 닫았습니다"
                              % closed)
                        return 0
                continue
            if result.action == "kill-session":
                target = result.arg
                doomed = registry_mod.load_registry().find(target)
                if doomed is not None:
                    for win in list(doomed["windows"]):
                        stop_window(win)
                    with_registry(lambda reg: reg.remove_session(target))
                if target == name:
                    name = other_session(name)
                    if name is None:
                        Client.leave_terminal()
                        print("[crow-cli] %s 세션을 삭제했습니다 "
                              "(남은 세션 없음)" % target)
                        return 0
                continue
            if result.action == "kill-pane":
                pane_id, confirmed = result.arg if \
                    isinstance(result.arg, tuple) else (result.arg, False)
                pane = registry_mod.pane_by_id(window, pane_id) or \
                    registry_mod.active_pane(window)
                answer = "y" if confirmed else ""
                if not confirmed:
                    Client.leave_terminal()
                    try:
                        answer = input("kill pane %s? [y/N] "
                                       % pane["name"]).strip().lower()
                    except EOFError:
                        answer = ""
                if answer == "y":
                    stop_pane(window, pane)

                    def drop2(reg):
                        found = reg.find(name)
                        if not found:
                            return
                        win = registry_mod.Registry.active_window(found)
                        reg.remove_pane(win, pane["id"])
                        if not win["panes"]:
                            reg.remove_window(found, win["id"])
                        if not found["windows"]:
                            reg.remove_session(name)
                    with_registry(drop2)
                    if registry_mod.load_registry().find(name) is None:
                        # its last pane: carry on in another session
                        closed, name = name, other_session(name)
                        if name is None:
                            Client.leave_terminal()
                            print("[crow-cli] %s 세션을 닫았습니다 "
                                  "(남은 세션 없음)" % closed)
                            return 0
                continue
            if result.action == "choose":
                chosen = with_registry(pick_session)
                if chosen and chosen != name:
                    name = chosen
                continue
            return 0
    finally:
        watch_stop.set()
        watch_wake.set()
        with FORWARD_LOCK:
            for proc in forwards.values():
                proc.terminate()
        Client.leave_terminal()


# -------------------------------------------------------------- commands
def parse_target(target):
    if not target:
        return None, None
    if ":" in target:
        name, _, win = target.partition(":")
        return name or None, win
    return target, None


def find_window(session, selector):
    if selector is None:
        return registry_mod.Registry.active_window(session)
    if selector.isdigit():
        idx = int(selector)
        if 0 <= idx < len(session["windows"]):
            return session["windows"][idx]
        return None
    for win in session["windows"]:
        if win["name"] == selector or win["id"].startswith(selector):
            return win
    return None


def find_pane(session, selector):
    """selector: [window][.pane] — indexes or names, default active."""
    win_selector, dot, pane_selector = (selector or "").partition(".")
    win = find_window(session, win_selector or None)
    if win is None:
        return None, None
    panes = registry_mod.window_panes(win)
    if not dot or not pane_selector:
        return win, registry_mod.active_pane(win)
    if pane_selector.isdigit():
        idx = int(pane_selector)
        return win, panes[idx] if 0 <= idx < len(panes) else None
    for pane in panes:
        if pane["name"] == pane_selector or pane["id"].startswith(
                pane_selector):
            return win, pane
    return win, None


def new_local_session(reg, cwd):
    """A fresh local session named after its folder (crow_cli, crow_cli-2…)."""
    cwd = cwd if cwd and os.path.isdir(cwd) else os.getcwd()
    base = re.sub(r"[^\w.\-]+", "-", os.path.basename(cwd.rstrip("/")))
    session = reg.create_session(free_name(reg, base.strip("-") or "session"))
    spawn_window(reg.add_window(session, cwd=cwd))
    return session["name"]


def cmd_new(args):
    name = args.session or "main"
    created = []

    def create(reg):
        session = reg.find(name)
        if session is None:
            session = reg.create_session(name)
        words = list(args.command or [])
        if words and words[0] == "--":
            words = words[1:]
        command = " ".join(words) if words else None
        win = reg.add_window(session, name=args.window_name,
                             cwd=os.path.abspath(args.directory)
                             if args.directory else os.getcwd(),
                             command=command)
        spawn_window(win)
        created.append(win)
    with_registry(create)
    if args.detached:
        print("%s:%s" % (name, created[0]["name"]))
        return 0
    return run_attach(name)


def cmd_ls(args):
    reg = registry_mod.load_registry()
    if not reg.data["sessions"]:
        print("no sessions (crow new to create one)")
        return 0
    for s in reg.data["sessions"]:
        print("%s: %d window(s) [%s] created %s" % (
            s["name"], len(s["windows"]), s["kind"],
            time.strftime("%H:%M", time.localtime(s["created_at"]))))
        for i, w in enumerate(s["windows"]):
            mark = "*" if i == s.get("active", 0) else " "
            panes = registry_mod.window_panes(w)
            print("  %s %d: %s [%d pane(s)]" % (mark, i, w["name"],
                                                len(panes)))
            for j, pane in enumerate(panes):
                pmark = "*" if j == w.get("active_pane", 0) else " "
                print("      %s %d.%d: %s (%s) %s" % (
                    pmark, i, j, pane["name"], pane_status(w, pane),
                    pane["cwd"]))
    return 0


def cmd_list_windows(args):
    reg = registry_mod.load_registry()
    session = get_session(reg, args.target)
    for i, w in enumerate(session["windows"]):
        panes = registry_mod.window_panes(w)
        print("%d: %s [%d pane(s)]" % (i, w["name"], len(panes)))
        for j, pane in enumerate(panes):
            print("  %d.%d: %s (%s) %s" % (i, j, pane["name"],
                                           pane_status(w, pane),
                                           pane["cwd"]))
    return 0


def cmd_new_window(args):
    name, _ = parse_target(args.target)

    def create(reg):
        session = get_session(reg, name)
        words = list(args.command or [])
        if words and words[0] == "--":
            words = words[1:]
        command = " ".join(words) if words else None
        current = registry_mod.Registry.active_window(session)
        source = registry_mod.active_pane(current) if current else None
        kind = pane_kind(current, source) if source else "local"
        if kind == "reverse":
            reject_reverse_extras(command, args.directory)
            win, _pane = add_reverse_pane(reg, session, current, source)
            if args.window_name:
                win["name"] = args.window_name
            print("%s:%s" % (session["name"], win["name"]))
            return
        meta = None
        if kind == "ssh" and command is None:  # the same host again
            command, meta = pane_clone(current, source)
        win = reg.add_window(session, name=args.window_name,
                             cwd=os.path.abspath(args.directory)
                             if args.directory else os.getcwd(),
                             command=command, meta=meta)
        spawn_window(win)
        print("%s:%s" % (session["name"], win["name"]))
    with_registry(create)
    return 0


def cmd_kill(args, window=False, pane=False):
    name, selector = parse_target(args.target)

    def kill(reg):
        session = get_session(reg, name)
        if pane:
            win, target_pane = find_pane(session, selector)
            if target_pane is None:
                raise SystemExit("crow-cli: no such pane")
            stop_pane(win, target_pane)
            reg.remove_pane(win, target_pane["id"])
            if not win["panes"]:
                reg.remove_window(session, win["id"])
            if not session["windows"]:
                reg.remove_session(session["name"])
            return
        if window:
            win = find_window(session, selector)
            if win is None:
                raise SystemExit("crow-cli: no such window")
            stop_window(win)
            reg.remove_window(session, win["id"])
            if not session["windows"]:
                reg.remove_session(session["name"])
        else:
            for win in list(session["windows"]):
                stop_window(win)
            reg.remove_session(session["name"])
    with_registry(kill)
    return 0


def cmd_select(args):
    name, selector = parse_target(args.target)

    def select(reg):
        session = get_session(reg, name)
        win = find_window(session, selector)
        if win is None:
            raise SystemExit("crow-cli: no such window")
        session["active"] = session["windows"].index(win)
    with_registry(select)
    return 0


def cmd_capture(args):
    name, selector = parse_target(args.target)
    reg = registry_mod.load_registry()
    session = get_session(reg, name)
    win, pane = find_pane(session, selector)
    if pane is None:
        raise SystemExit("crow-cli: no such pane")
    if (pane.get("meta", {}) or win.get("meta", {})).get("remote_host"):
        raise SystemExit("crow-cli: capture is local-only for now; "
                         "attach to the remote window instead")
    data = daemon_mod.capture(pane["id"], root=pane_root(win, pane))
    if data is None:
        raise SystemExit("crow-cli: window is not running")
    if data.startswith(b"\x1bc"):
        data = data[2:]
    sys.stdout.buffer.write(data)
    if data and not data.endswith(b"\n"):
        sys.stdout.buffer.write(b"\n")
    return 0


def cmd_info(args):
    name, selector = parse_target(args.target)
    reg = registry_mod.load_registry()
    session = get_session(reg, name)
    win, pane = find_pane(session, selector)
    if pane is None:
        raise SystemExit("crow-cli: no such pane")
    meta = pane.get("meta", {}) or win.get("meta", {})
    if meta.get("remote_host"):
        result = remote_exec(remote_record(meta),
                             ["~/.crow-cli/bin/crow-session", "info",
                              pane["id"]], check=False)
        print(result.stdout.strip() or "(unavailable)")
        return 0
    cwd = daemon_mod.info(pane["id"], root=pane_root(win, pane))
    print(cwd or "(not running)")
    return 0 if cwd else 1


def reject_reverse_extras(command, directory):
    if command or directory:
        raise SystemExit("crow-cli: 리버스 세션의 새 pane/창은 같은 에이전트로 "
                         "열립니다 (명령·-c 폴더는 지정할 수 없어요)")


def cmd_split_window(args):
    name, selector = parse_target(args.target)
    direction = "h" if args.vertical else "v"

    def split(reg):
        session = get_session(reg, name)
        win, target = find_pane(session, selector)
        if target is None:
            raise SystemExit("crow-cli: no such pane")
        words = list(args.command or [])
        if words and words[0] == "--":
            words = words[1:]
        if pane_kind(win, target) == "reverse":
            reject_reverse_extras(words, args.directory)
            _win, pane = add_reverse_pane(reg, session, win, target,
                                          direction)
            print("%s:%s.%d split %s (agent)" % (
                session["name"], win["name"],
                registry_mod.window_panes(win).index(pane),
                "left/right" if direction == "v" else "top/bottom"))
            return
        cwd = daemon_mod.info(target["id"],
                              root=pane_root(win, target)) or target["cwd"]
        if args.directory:
            cwd = os.path.abspath(args.directory)
        command, meta = pane_clone(win, target,
                                   " ".join(words) if words else None)
        pane = reg.add_pane(win, cwd=cwd, command=command,
                            direction=direction, target_id=target["id"],
                            meta=meta)
        spawn_pane(win, pane)
        print("%s:%s.%d split %s" % (session["name"], win["name"],
                                     registry_mod.window_panes(
                                         win).index(pane),
                                     "left/right" if direction == "v"
                                     else "top/bottom"))
    with_registry(split)
    return 0


def cmd_select_pane(args):
    name, selector = parse_target(args.target)

    def select(reg):
        session = get_session(reg, name)
        win, pane = find_pane(session, selector)
        if pane is None:
            raise SystemExit("crow-cli: no such pane")
        session["active"] = session["windows"].index(win)
        win["active_pane"] = registry_mod.window_panes(win).index(pane)
    with_registry(select)
    return 0


def cmd_rename(args):
    name, selector = parse_target(args.target)
    registry_mod.validate_name(args.new_name)

    def rename(reg):
        session = get_session(reg, name)
        if args.window:
            win = find_window(session, selector)
            win["name"] = args.new_name
        else:
            session["name"] = args.new_name
    with_registry(rename)
    return 0


# ------------------------------------------------------------ host admin
def cmd_hosts(args):
    reg = registry_mod.load_registry()
    hosts = reg.data.get("hosts", [])
    if not hosts:
        print("no saved hosts. Add one: crow host add NAME "
              "--address user@server")
        return 0
    for host in hosts:
        extra = ""
        if host.get("port"):
            extra += " port=%s" % host["port"]
        extra += " key=%s" % (host.get("identity") or "기본(자동)")
        if host.get("last_used"):
            extra += " last=%s" % time.strftime(
                "%m-%d %H:%M", time.localtime(host["last_used"]))
        print("%s: %s%s" % (host["name"], host["address"], extra))
    return 0


def derive_host_name(address):
    host = address.rpartition("@")[2] or address
    if re.match(r"^[0-9.]+$", host):
        return host  # an IP's first octet says nothing
    name = re.sub(r"[^\w.\-]+", "-", host.split(".")[0]).strip("-")
    return name or "host"


def host_form_keys():
    """(label, path) choices for the UI host form: managed keys first."""
    reg = registry_mod.load_registry()
    choices, seen = [], set()
    for key in reg.data.get("keys", []):
        path = os.path.expanduser(key["path"])
        seen.add(path)
        choices.append((key["name"], path))
    for key in discover_system_keys():
        if key["path"] not in seen:
            choices.append(("~/.ssh/" + key["name"], key["path"]))
    return choices


def host_form_save(address, port_text, identity, original=None, name=None):
    """Save a host from the UI form; ValueError carries the message.
    `original` is the name of the host being edited; `name` is the alias
    typed in the form (empty = keep the old one / derive from address)."""
    port = None
    if port_text:
        if not port_text.isdigit() or not 0 < int(port_text) < 65536:
            raise ValueError("포트는 1~65535 사이 숫자여야 해요")
        port = int(port_text)
    name = name or original or derive_host_name(address)
    try:
        registry_mod.validate_name(name)
    except ValueError:
        raise ValueError("별칭은 글자·숫자·_ . - 만 (공백 없이 64자 이내)")

    def save(reg):
        old = find_host(reg, original) if original else None
        if original and old is None:
            raise ValueError("이미 삭제된 호스트예요: %s" % original)
        clash = find_host(reg, name)
        if clash is not None and clash is not old and \
                (original or clash["address"] != address):
            raise ValueError("이미 있는 별칭이에요: %s" % name)
        if old is not None:
            old["name"] = name  # rename in place, keeping its position
        return save_host(reg, name, address, port, identity)
    return with_registry(save)


def remove_host(name):
    def remove(reg):
        hosts = reg.data.get("hosts", [])
        reg.data["hosts"] = [h for h in hosts if h["name"] != name]
        return len(reg.data["hosts"]) != len(hosts)
    return with_registry(remove)


def host_form_delete(host):
    name = host.get("name", "")
    if not remove_host(name):
        return "%s: 이미 없는 호스트예요" % name
    return "%s 삭제함" % name


def save_host(reg, name, address, port=None, identity=None):
    registry_mod.validate_name(name)
    existing = find_host(reg, name)
    record = {"name": name, "address": address, "port": port,
              "identity": identity,
              "last_used": existing.get("last_used") if existing else None}
    if existing:
        reg.data["hosts"][reg.data["hosts"].index(existing)] = record
    else:
        reg.data.setdefault("hosts", []).append(record)
    return record


def cmd_host_add(args):
    name, address = args.name, args.address
    if name and not address and ("@" in name or "." in name):
        # `crow host add user@host` — one field is enough.
        address, name = name, None
    if not address:
        try:
            address = input("SSH 주소 (user@host 또는 host만): ").strip()
        except EOFError:
            address = ""
    if not address:
        raise SystemExit("crow-cli: SSH 주소가 필요합니다 "
                         "(user@host 또는 host)")
    name = name or derive_host_name(address)

    identity = args.identity
    if args.key:
        key = with_registry(lambda reg: find_key(reg, args.key))
        if key is None:
            raise SystemExit("crow-cli: no such key %r (crow keys)"
                             % args.key)
        identity = key["path"]

    def add(reg):
        save_host(reg, name, address, args.port, identity)
        print("%s: %s (키: %s)" % (
            name, address,
            identity or "기본 키 자동 탐색 ~/.ssh/id_*"))
    with_registry(add)
    return 0


def cmd_host_rm(args):
    if not remove_host(args.name):
        raise SystemExit("crow-cli: no saved host %r" % args.name)
    print("removed %s" % args.name)
    return 0


def cmd_host_edit(args):
    if args.port is not None and not 0 < args.port < 65536:
        raise SystemExit("crow-cli: 포트는 1~65535 사이 숫자여야 해요")
    if args.rename:
        registry_mod.validate_name(args.rename)

    def edit(reg):
        host = find_host(reg, args.name)
        if host is None:
            raise SystemExit("crow-cli: no saved host %r (crow hosts)"
                             % args.name)
        if args.rename and args.rename != host["name"] \
                and find_host(reg, args.rename):
            raise SystemExit("crow-cli: host %r already exists"
                             % args.rename)
        if args.address:
            host["address"] = args.address
        if args.port is not None:
            host["port"] = args.port
        if args.default_port:
            host["port"] = None
        if args.key:
            key = find_key(reg, args.key)
            if key is None:
                raise SystemExit("crow-cli: no such key %r (crow keys)"
                                 % args.key)
            host["identity"] = key["path"]
        elif args.identity:
            host["identity"] = args.identity
        elif args.default_key:
            host["identity"] = None
        if args.rename:
            host["name"] = args.rename
        return dict(host)
    host = with_registry(edit)
    print("%s: %s%s (키: %s)" % (
        host["name"], host["address"],
        " port=%s" % host["port"] if host.get("port") else "",
        host.get("identity") or "기본 키 자동 탐색 ~/.ssh/id_*"))
    return 0


# -------------------------------------------------------------- ssh keys
def key_fingerprint(path):
    """(display dict) from ssh-keygen -lf; works on the public blob, so
    passphrase-protected keys still report a fingerprint (Crow-style)."""
    path = os.path.expanduser(path)
    if os.path.isfile(path + ".pub"):
        path += ".pub"
    try:
        out = subprocess.run(["ssh-keygen", "-lf", path],
                             stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    parts = out.stdout.split()
    if len(parts) < 4:
        return None
    return {"bits": parts[0], "sha256": parts[1],
            "type": parts[-1].strip("()")}


def _is_private_key(path):
    try:
        with open(path, "rb") as fh:
            head = fh.read(4096)
    except OSError:
        return False
    return b"PRIVATE KEY-----" in head or \
        head.startswith(b"PuTTY-User-Key-File")


def _config_identity_files():
    """IdentityFile paths named in ~/.ssh/config (and files it Includes)."""
    found, seen = [], set()

    def read(path, depth):
        path = os.path.expanduser(path)
        if depth > 3 or path in seen:
            return
        seen.add(path)
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
        except OSError:
            return
        for line in lines:
            parts = line.strip().split(None, 1)
            if len(parts) != 2 or parts[0].startswith("#"):
                continue
            key, value = parts[0].lower(), parts[1].split("#")[0].strip()
            value = value.strip('"')
            if key == "identityfile" and "%" not in value:
                found.append(os.path.expanduser(value))
            elif key == "include":
                for pattern in value.split():
                    pattern = os.path.expanduser(pattern)
                    if not os.path.isabs(pattern):
                        pattern = os.path.expanduser("~/.ssh/" + pattern)
                    for inc in sorted(glob.glob(pattern)):
                        read(inc, depth + 1)
    read("~/.ssh/config", 0)
    return found


def discover_system_keys(fingerprints=True):
    """Private keys the user already has: files in ~/.ssh and its
    subfolders, plus IdentityFile entries of ~/.ssh/config wherever they
    live (Crow's automatic discovery). fingerprints=False skips
    ssh-keygen (cheap enough for the sidebar)."""
    base = os.path.expanduser("~/.ssh")
    candidates = []
    if os.path.isdir(base):
        for root, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if not d.startswith(".")) \
                if root == base else []  # one level of subfolders
            for name in sorted(files):
                if not name.endswith(".pub"):
                    candidates.append(os.path.join(root, name))
    candidates += _config_identity_files()
    found, seen = [], set()
    for path in candidates:
        real = os.path.realpath(path)
        if real in seen or not os.path.isfile(path) or \
                not _is_private_key(path):
            continue
        seen.add(real)
        if path.startswith(base + os.sep):
            name = os.path.relpath(path, base)
        else:
            name = path.replace(os.path.expanduser("~"), "~", 1)
        key = {"name": name, "path": path}
        if fingerprints:
            # A key whose fingerprint can't be read (old passphrase PEM
            # without .pub) is still the user's key: list it anyway.
            key.update(key_fingerprint(path) or {})
        found.append(key)
    return found


def key_entries(reg=None, fingerprints=True):
    """Managed keys, then ~/.ssh keys not already managed; each with
    origin, managed flag and the saved hosts that use it."""
    reg = reg or registry_mod.load_registry()
    hosts = reg.data.get("hosts", [])

    def users(path):
        return [h["name"] for h in hosts if h.get("identity")
                and os.path.expanduser(h["identity"]) == path]
    entries, seen = [], set()
    for key in reg.data.get("keys", []):
        path = os.path.expanduser(key["path"])
        seen.add(path)
        info = key_fingerprint(path) or {} if fingerprints else {}
        entries.append(dict(info, name=key["name"], path=path,
                            managed=True, imported=key.get("imported"),
                            origin="관리됨", hosts=users(path)))
    for key in discover_system_keys(fingerprints):
        if key["path"] not in seen:
            entries.append(dict(key, managed=False, origin="~/.ssh",
                                hosts=users(key["path"])))
    return entries


def public_key_text(key):
    """The one-line public key, or None (passphrase key without .pub)."""
    pub_path = key["path"] + ".pub"
    if os.path.isfile(pub_path):
        with open(pub_path) as fh:
            return fh.read().strip()
    out = subprocess.run(["ssh-keygen", "-y", "-P", "", "-f", key["path"]],
                         capture_output=True, text=True,
                         stdin=subprocess.DEVNULL)
    if out.returncode == 0:
        return "%s %s" % (out.stdout.strip(), key["name"])
    return None


def copy_public_key(key):
    """Public key -> macOS clipboard; returns a message for the UI."""
    text = public_key_text(key)
    if text is None:
        return "공개키를 읽을 수 없어요 (%s.pub 없음)" % key["name"]
    try:
        subprocess.run(["pbcopy"], input=text, text=True, check=True,
                       timeout=5)
    except (OSError, subprocess.SubprocessError):
        return "클립보드 복사 실패 (pbcopy 없음)"
    return "%s 공개키를 클립보드에 복사했어요" % key["name"]


def clean_key_name(name):
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", name or "").strip("-")


def generate_key(name, passphrase="", key_type="ed25519"):
    """ssh-keygen ~/.ssh/crow_NAME and register it; returns the record."""
    name = clean_key_name(name)
    if not name:
        raise ValueError("키 이름이 필요합니다")
    if find_key(registry_mod.load_registry(), name):
        raise ValueError("이미 있는 키 이름입니다: %s" % name)
    ssh_dir_path = os.path.expanduser("~/.ssh")
    os.makedirs(ssh_dir_path, mode=0o700, exist_ok=True)
    path = os.path.join(ssh_dir_path, "crow_" + name)
    if os.path.exists(path):
        raise ValueError("이미 있습니다: %s" % path)
    gen = ["ssh-keygen", "-t", key_type, "-f", path, "-N", passphrase,
           "-C", name + "@crow-cli"]
    if key_type == "rsa":
        gen[3:3] = ["-b", "4096"]
    result = subprocess.run(gen, capture_output=True, text=True,
                            stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        raise ValueError("키 생성 실패: %s" % result.stderr.strip())
    record = {"name": name, "path": path, "imported": False,
              "created_at": time.time()}
    with_registry(lambda reg: reg.data.setdefault("keys", []).append(record))
    return record


def rename_key(old, new):
    new = clean_key_name(new)
    if not new:
        raise ValueError("새 이름이 필요합니다")

    def rename(reg):
        keys = reg.data.get("keys", [])
        if any(k["name"] == new for k in keys):
            raise ValueError("이미 있는 키 이름입니다: %s" % new)
        for key in keys:
            if key["name"] == old:
                key["name"] = new
                return new
        raise ValueError("관리 중인 키가 아닙니다: %s" % old)
    return with_registry(rename)


def remove_key(name, delete_files=False):
    """Unregister a managed key (and optionally its crow-generated
    files). Keys still used by a saved host are refused."""
    def remove(reg):
        key = next((k for k in reg.data.get("keys", [])
                    if k["name"] == name), None)
        if key is None:
            raise ValueError("관리 중인 키가 아닙니다. ~/.ssh 키는 "
                             "파일로 직접 지우세요")
        path = os.path.expanduser(key["path"])
        users = [h["name"] for h in reg.data.get("hosts", [])
                 if h.get("identity")
                 and os.path.expanduser(h["identity"]) == path]
        if users:
            raise ValueError("%s 호스트가 사용 중인 키입니다. 호스트 키를 "
                             "먼저 바꾸세요" % ", ".join(users))
        reg.data["keys"].remove(key)
        return key
    key = with_registry(remove)
    deleted = False
    if delete_files and not key.get("imported"):
        for target in (key["path"], key["path"] + ".pub"):
            if os.path.exists(target):
                os.unlink(target)
                deleted = True
    return key, deleted


def key_screen(action, arg, notice):
    """The UI key actions that need typing (name, passphrase, server
    password) run on the plain terminal between attaches."""
    sys.stdout.write("\x1b[2J\x1b[H")
    sys.stdout.flush()
    try:
        if action == "key-generate":
            print("[crow-cli] 새 SSH 키 (Ed25519, ~/.ssh/crow_<이름>)")
            name = input("키 이름: ").strip()
            passphrase = getpass.getpass("키 암호 [Enter면 없음]: ")
            record = generate_key(name, passphrase)
            info = key_fingerprint(record["path"]) or {}
            print("✓ %s 생성됨 %s" % (record["name"], info.get("sha256", "")))
            print(copy_public_key(dict(record)))
        elif action == "key-rename":
            print("[crow-cli] 키 이름 변경: %s" % arg["name"])
            new = rename_key(arg["name"], input("새 이름: ").strip())
            print("✓ %s → %s" % (arg["name"], new))
    except ValueError as error:
        print("✗ %s" % error)
    except (KeyboardInterrupt, EOFError):
        print("\n취소됨")
    try:
        pause()
    except (KeyboardInterrupt, EOFError):
        pass


def find_key(reg, ref):
    """A managed key (registry) or a ~/.ssh key, by name or path."""
    if not ref:
        return None
    for key in reg.data.get("keys", []):
        if key["name"] == ref:
            return dict(key, managed=True)
    for key in discover_system_keys():
        if key["name"] == ref:
            return dict(key, managed=False)
    path = os.path.expanduser(ref)
    if os.path.isfile(path):
        info = key_fingerprint(path) or {}
        return dict({"name": os.path.basename(path), "path": path},
                    managed=False, **info)
    return None


def cmd_keys(_args):
    entries = key_entries()
    if not entries:
        print("no ssh keys. Create one: crow key add work")
        return 0
    for key in entries:
        used = " (호스트: %s)" % ", ".join(key["hosts"]) if key["hosts"] else ""
        print("%s: %s %s [%s] %s%s" % (
            key["name"], key.get("type", "?"), key.get("sha256", "?"),
            key["origin"], key["path"], used))
    return 0


def cmd_key_add(args):
    name = clean_key_name(args.name)
    if not name:
        raise SystemExit("crow-cli: 키 이름이 필요합니다")
    if args.file:
        path = os.path.abspath(os.path.expanduser(args.file))
        if not os.path.isfile(path) or not key_fingerprint(path):
            raise SystemExit("crow-cli: OpenSSH 개인키 파일이 아닙니다: %s"
                             % path)
        record = {"name": name, "path": path, "imported": True,
                  "created_at": time.time()}

        def add_imported(reg):
            if find_key(reg, name):
                raise SystemExit("crow-cli: 이미 있는 키 이름입니다")
            reg.data.setdefault("keys", []).append(record)
        with_registry(add_imported)
        print("%s: %s 가져옴" % (name, path))
        return 0
    passphrase = args.passphrase
    if passphrase is None:
        passphrase = getpass.getpass("키 암호 [Enter면 없음]: ") \
            if sys.stdin.isatty() else ""
    try:
        record = generate_key(name, passphrase, args.type)
    except ValueError as error:
        raise SystemExit("crow-cli: %s" % error)
    info = key_fingerprint(record["path"]) or {}
    print("%s: %s %s 생성됨 (%s)" % (name, info.get("type", "?"),
                                     info.get("sha256", ""), record["path"]))
    print("서버에 설치: crow key install %s <호스트>" % name)
    return 0


def cmd_key_show(args):
    reg = registry_mod.load_registry()
    key = find_key(reg, args.name)
    if key is None:
        raise SystemExit("crow-cli: no such key %r (crow keys)" % args.name)
    info = key_fingerprint(key["path"]) or {}
    print("%s: %s %s" % (key["name"], info.get("type", "?"),
                         info.get("sha256", "?")))
    print("개인키: %s" % key["path"])
    text = public_key_text(key)
    print("공개키: " + (text or "(암호가 걸린 키 — %s.pub 파일이 없습니다)"
                        % key["path"]))
    return 0


def cmd_key_copy(args):
    key = find_key(registry_mod.load_registry(), args.name)
    if key is None:
        raise SystemExit("crow-cli: no such key %r (crow keys)" % args.name)
    print(copy_public_key(key))
    return 0


def cmd_key_rename(args):
    try:
        new = rename_key(args.name, args.new_name)
    except ValueError as error:
        raise SystemExit("crow-cli: %s" % error)
    print("%s → %s" % (args.name, new))
    return 0


def cmd_key_rm(args):
    reg = registry_mod.load_registry()
    key = next((k for k in reg.data.get("keys", [])
                if k["name"] == args.name), None)
    delete_files = False
    if key and not key.get("imported") and os.path.isfile(key["path"]):
        delete_files = args.force or input(
            "%s 와 .pub 파일도 지울까요? [y/N] " % key["path"]
        ).strip().lower() == "y"
    try:
        _key, deleted = remove_key(args.name, delete_files)
    except ValueError as error:
        raise SystemExit("crow-cli: %s" % error)
    print("%s: %s" % (args.name, "파일까지 삭제함" if deleted
                      else "등록 해제 (파일은 그대로)"))
    return 0


def check_host(record):
    """연결 + 키 인증 확인 (Crow의 키 확인). Returns True if ssh works."""
    from .client import Client
    print("호스트: %s%s" % (record["address"],
                            ":%s" % record["port"]
                            if record.get("port") else ""))
    identity = record.get("identity")
    if identity:
        info = key_fingerprint(identity)
        print("사용 키: %s %s" % (identity,
                                  info["sha256"] if info else "(읽기 실패)"))
    else:
        print("사용 키: 기본 키 자동 탐색 (~/.ssh/id_*, ssh-agent)")
    args = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
    if record.get("port"):
        args += ["-p", str(record["port"])]
    if identity:
        args += ["-o", "IdentitiesOnly=yes", "-i",
                 os.path.expanduser(identity)]
    args += [record["address"], "true"]
    result = subprocess.run(args, capture_output=True, text=True,
                            timeout=15, stdin=subprocess.DEVNULL)
    if result.returncode == 0:
        print("✓ 연결·인증 성공 — 비밀번호 없이 바로 접속됩니다")
        return True
    state = Client.classify_probe_error(result.stderr or "")
    print("✗ %s" % state)
    if "인증" in state:
        print("  → 비밀번호로 접속해 키부터 넣으려면: crow ssh %s"
              % (record.get("name") or record["address"]))
    return False


def cmd_host_check(args):
    reg = registry_mod.load_registry()
    record = host_record(args.name, reg)
    return 0 if check_host(record) else 1


# -------------------------------------------------------------- ssh 접속
def ssh_command(record):
    base = " ".join(shlex.quote(a) for a in ssh_args_for(record))
    # A normal logout closes the session. ssh's own failures (exit 255:
    # broken pipe, timeout, auth) keep the pane and ask what to do next.
    return (
        "while :; do " + base + "; [ $? -ne 255 ] && exit 0; echo; "
        "printf '[crow-cli] ssh 연결이 끊겼습니다 — Enter: 다시 접속 · "
        "q: 연결 끊기 · s: 로컬 셸 '; read -r a || exit 0; "
        "case \"$a\" in q|Q) exit 0;; s|S) exec ${SHELL:-/bin/sh};; esac; "
        "done")


def ssh_session_name(record):
    return "ssh-" + derive_host_name(record.get("name") or
                                     record["address"])


def disconnect_host(record):
    """Close the host's ssh session. Returns its name, or None."""
    name = ssh_session_name(record)

    def kill(reg):
        session = reg.find(name)
        if session is None or session["kind"] != "ssh":
            return None
        for win in list(session["windows"]):
            stop_window(win)
        reg.remove_session(name)
        return name
    return with_registry(kill)


def outtrace_note(text):
    from . import outtrace
    outtrace.note("error", text)


def other_session(exclude):
    """The most recently attached session other than exclude (a name, or
    a set of names)."""
    if isinstance(exclude, str) or exclude is None:
        exclude = {exclude}
    sessions = [s for s in registry_mod.load_registry().data["sessions"]
                if s["name"] not in exclude]
    if not sessions:
        return None
    return max(sessions, key=lambda s: s.get("last_attached") or 0)["name"]


def ensure_ssh_session(reg, record):
    name = ssh_session_name(record)
    registry_mod.validate_name(name)
    if reg.find(name):
        return name
    session = reg.create_session(name, kind="ssh")
    win = reg.add_window(session, name="ssh", cwd=os.getcwd(),
                         command=ssh_command(record),
                         meta={"ssh_host": record["address"],
                               "ssh_host_name": record.get("name")})
    spawn_window(win)
    return name


def cmd_host_disconnect(args):
    record = host_record(args.name, registry_mod.load_registry())
    closed = disconnect_host(record)
    if closed is None:
        raise SystemExit("crow-cli: %s에 열린 SSH 세션이 없습니다" % args.name)
    print("closed %s" % closed)
    return 0


def cmd_ssh(args):
    reg = registry_mod.load_registry()
    record = host_record(args.host, reg)
    name = with_registry(lambda reg: ensure_ssh_session(reg, record))
    print("%s: ssh %s" % (name, record["address"]))
    if args.detached:
        return 0
    return run_attach(name)


# --------------------------------------------------------- reverse agent
def free_name(reg, base):
    """base, then base-2, base-3, … — the first unused session name."""
    name, n = base, 1
    while reg.find(name):
        n += 1
        name = "%s-%d" % (base, n)
    return name


def find_reverse_session(reg, provider, client_root, host=None,
                         local=False):
    """An existing reverse session for the same provider, folder and host
    (re-selecting it in the panel reopens it instead of launching anew)."""
    root = tools_mod.canonical(client_root)
    address = None if local else (host or {}).get("address")
    for session in reg.data["sessions"]:
        if not session["kind"].startswith("reverse-agent") or \
                not session["windows"]:
            continue
        meta = session["windows"][0].get("meta", {})
        if meta.get("provider") == provider and \
                meta.get("client_root") == root and \
                meta.get("remote_host") == address:
            return session["name"]
    return None


def remote_prepare(record, request):
    """Run agent-prepare on the server (runtime already installed)."""
    result = subprocess.run(
        ssh_base(record) + ["python3 ~/.crow-cli/lib/crow agent-prepare"],
        input=json.dumps(request), capture_output=True, text=True,
        timeout=60)
    if result.returncode != 0:
        raise SystemExit("crow-cli: remote prepare failed: %s"
                         % result.stderr.strip())
    return json.loads(result.stdout.strip().splitlines()[-1])


def reverse_history(provider, client_root, host_ref=None, local=False):
    """Earlier conversations of `provider` for this client folder on the
    host: [{"id", "title", "updated"}], newest first. Raises with a short
    reason when the host can't be asked."""
    if local:
        return []  # sandboxes are per session; nothing to come back to
    client_root = tools_mod.canonical(client_root)
    reg = registry_mod.load_registry()
    record = host_record(host_ref, reg)
    request = json.dumps({"provider": provider,
                          "client_id": reg.data["client_id"],
                          "client_root": client_root})

    args = ssh_base(record)
    # Runs behind the attached screen: never let ssh ask for a password.
    args = args[:1] + ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"] \
        + args[1:] + ["python3 ~/.crow-cli/lib/crow agent-history"]
    result = subprocess.run(args, input=request, capture_output=True,
                            text=True, timeout=30)
    if result.returncode != 0 and "agent-history" in result.stderr:
        raise ValueError("서버의 crow-cli가 오래됐어요 — 에이전트를 한 번 "
                         "새로 실행하면 업데이트돼요")
    if result.returncode != 0:
        detail = (result.stderr or "").strip().splitlines()
        raise ValueError(detail[-1][:120] if detail else
                         "서버에 물어보지 못했어요")
    return json.loads(result.stdout.strip().splitlines()[-1])


def remote_start(record, pane_id, cwd, command):
    """Start a pane's agent PTY on the server."""
    try:
        remote_exec(record, ["~/.crow-cli/bin/crow-session", "attach",
                             pane_id, cwd, command], timeout=30)
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or "").strip().splitlines()
        raise SystemExit("서버에서 에이전트 세션 시작 실패%s"
                         % ((": " + detail[-1][:160]) if detail else ""))


def start_reverse_pane(window, pane, client_id):
    """Run another instance of a reverse session's agent in `pane`, whose
    meta names the provider, host and client folder: a fresh launch is
    prepared on the server (or the local sandbox) and started in the
    pane's PTY. Fills in the pane's cwd/command/meta."""
    meta = pane["meta"]
    bridge = ensure_bridge(meta["client_root"])
    request = {"provider": meta["provider"], "client_id": client_id,
               "client_root": meta["client_root"],
               "project_notes": reverse_mod.project_notes(
                   meta["client_root"]),
               "bridge_host": "127.0.0.1", "token": bridge["token"]}
    if meta.get("remote_host"):
        record = remote_record(meta)
        request.update(bridge_port=meta["bridge_remote_port"],
                       python="python3",
                       runtime_path="$HOME/.crow-cli/lib/crow")
        ensure_runtime(record)  # never start an agent on a stale copy
        prepared = remote_prepare(record, request)
        remote_start(record, pane["id"], prepared["directory"],
                     prepared["command"])
        meta["remote_socket"] = remote_socket_for(meta, pane["id"])
    else:
        request.update(bridge_port=bridge["port"], python=sys.executable,
                       runtime_path=ENTRY, server_home=meta["server_home"])
        prepared = reverse_mod.prepare(request)
        pane["command"] = prepared["command"]
    pane["cwd"] = prepared["directory"]
    meta["token"] = bridge["token"]
    meta["server_directory"] = prepared["directory"]
    meta["agent_id"] = prepared.get("agent_id")
    if not meta.get("remote_host"):
        spawn_pane(window, pane)


def add_reverse_pane(reg, session, window, target, direction=None):
    """A new pane next to `target` (direction "v"/"h") or a new window
    (direction None) in a reverse session, running a fresh instance of
    the same agent on the same host and client folder. Raising leaves
    the registry unsaved, so a failed start adds nothing."""
    meta = dict(target.get("meta") or window.get("meta", {}))
    if meta.get("remote_host"):
        meta.pop("session_root", None)  # set in memory per attach
    if not meta.get("client_root") or not meta.get("provider"):
        raise ValueError("이 pane은 리버스 에이전트가 아닙니다")
    if direction:
        pane = reg.add_pane(window, cwd=target["cwd"], direction=direction,
                            target_id=target["id"], meta=meta)
    else:
        names = set(w["name"] for w in session["windows"])
        base, n = meta["provider"], 1
        win_name = base
        while win_name in names:
            n += 1
            win_name = "%s-%d" % (base, n)
        window = reg.add_window(session, name=win_name, cwd=target["cwd"],
                                meta=meta)
        pane = registry_mod.active_pane(window)
    start_reverse_pane(window, pane, reg.data["client_id"])
    return window, pane


def change_reverse_folder(reg, window, pane_id, client_root=None,
                          provider=None):
    """Point a reverse pane at another client folder and/or another agent
    (provider). The folder is baked
    into the agent's instructions and its server-side storage, so the old
    agent is replaced by a fresh one (new conversation) in the same
    layout slot. The pane gets a new id, so the new PTY starts before the
    old one stops and a failed start leaves the old agent running. Returns the pane, or None if the folder
    is unchanged. Raising leaves the registry unsaved."""
    pane = registry_mod.pane_by_id(window, pane_id)
    if pane is None:
        raise ValueError("pane을 찾을 수 없습니다")
    meta = dict(pane.get("meta") or window.get("meta", {}))
    if not meta.get("client_root") or not meta.get("provider"):
        raise ValueError("이 pane은 리버스 에이전트가 아닙니다")
    client_root = tools_mod.canonical(client_root or meta["client_root"])
    if not os.path.isdir(client_root):
        raise ValueError("폴더가 없습니다: %s" % client_root)
    provider = provider or meta["provider"]
    if provider not in reverse_mod.PROVIDERS:
        raise ValueError("모르는 에이전트입니다: %s" % provider)
    if meta["client_root"] == client_root and meta["provider"] == provider:
        return None
    moved = meta["client_root"] != client_root
    old = dict(pane)
    meta["client_root"] = client_root
    meta["provider"] = provider
    meta.pop("session_id", None)  # a new conversation either way
    if moved and meta.get("remote_host"):
        meta.pop("session_root", None)  # set in memory per attach
        # The session's -R port is bound to the old folder's bridge.
        meta["bridge_remote_port"] = random.randint(49152, 65000)
    new_id = str(uuid.uuid4())

    def relabel(tree):
        if not tree:
            return tree
        if "leaf" in tree:
            return registry_mod.leaf(new_id) if tree["leaf"] == pane_id \
                else tree
        return dict(tree, a=relabel(tree.get("a")), b=relabel(tree.get("b")))
    window["layout"] = relabel(window.get("layout"))
    if window.get("zoomed") == pane_id:
        window["zoomed"] = new_id
    pane.update(id=new_id, meta=meta, exited=None, created_at=time.time())
    if len(window["panes"]) == 1:
        for key in ("client_root", "bridge_remote_port", "provider"):
            if key in meta:
                window.setdefault("meta", {})[key] = meta[key]
    start_reverse_pane(window, pane, reg.data["client_id"])
    stop_pane(window, old)  # only once the new agent is up
    return pane


def launch_reverse_agent(provider, client_root, name=None, host_ref=None,
                         local=False, session_id=None):
    """Create (but do not attach) a reverse-agent session. Shared by the
    reverse-agent CLI command and the in-UI reverse panel."""
    client_root = tools_mod.canonical(client_root)
    if not os.path.isdir(client_root):
        raise SystemExit("crow-cli: --dir %s is not a directory"
                         % client_root)
    bridge = ensure_bridge(client_root)
    if not name:
        name = with_registry(lambda reg: free_name(reg, "reverse-" + provider))
    registry_mod.validate_name(name)
    client_id = with_registry(lambda reg: reg.data["client_id"])
    record = None

    if local:
        sandbox = os.path.join(registry_mod.home(), "sandboxes", name)
        server_home = os.path.join(sandbox, "home")
        session_root = os.path.join(sandbox, "sessions")
        os.makedirs(server_home, mode=0o700, exist_ok=True)
        request = {"provider": provider, "client_id": client_id,
                   "client_root": client_root,
                   "bridge_host": "127.0.0.1",
                   "bridge_port": bridge["port"], "token": bridge["token"],
                   "python": sys.executable, "runtime_path": ENTRY,
                   "server_home": server_home}
        if session_id:
            request["session_id"] = session_id
        request["project_notes"] = reverse_mod.project_notes(client_root)
        prepared = reverse_mod.prepare(request)
        meta = {"client_root": client_root, "session_root": session_root,
                "server_home": server_home, "provider": provider,
                "server_directory": prepared["directory"],
                "agent_id": prepared.get("agent_id"),
                "token": bridge["token"]}
        cwd = prepared["directory"]
        command = prepared["command"]
    else:
        reg = registry_mod.load_registry()
        if host_ref:
            record = host_record(host_ref, reg)
        elif reg.data.get("hosts"):
            record = reg.data["hosts"][0]
            eprint("crow-cli: using saved host %s (%s)"
                   % (record["name"], record["address"]))
        else:
            raise SystemExit("crow-cli: reverse-agent needs --host "
                             "user@server, a saved host (crow host add), "
                             "or --local for a sandbox)")
        host = record
        eprint("crow-cli: checking the runtime on %s ..." % record["address"])
        try:
            ensure_runtime(host)
        except subprocess.CalledProcessError as error:
            detail = (error.stderr or "").strip().splitlines()
            raise SystemExit(
                "서버 접속/설치 실패 (ssh 종료 %s)%s — 주소·포트·키와 "
                "서버의 python3/cc를 확인하세요"
                % (error.returncode,
                   (": " + detail[-1][:160]) if detail else ""))
        remote_port = random.randint(49152, 65000)
        request = {"provider": provider, "client_id": client_id,
                   "client_root": client_root,
                   "bridge_host": "127.0.0.1", "bridge_port": remote_port,
                   "token": bridge["token"], "python": "python3",
                   "runtime_path": "$HOME/.crow-cli/lib/crow",
                   "project_notes": reverse_mod.project_notes(client_root)}
        if session_id:
            request["session_id"] = session_id
        tunnel = subprocess.Popen(
            ssh_tunnel_args(record, ["-R", "127.0.0.1:%d:127.0.0.1:%d"
                                     % (remote_port, bridge["port"])]),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        try:
            time.sleep(1.0)
            if tunnel.poll() is not None:
                raise SystemExit("crow-cli: ssh -R tunnel failed")
            prepared = remote_prepare(host, request)
        finally:
            tunnel.terminate()
        uid = remote_exec(host, ["id", "-u"]).stdout.strip()
        meta = {"client_root": client_root, "provider": provider,
                "server_directory": prepared["directory"],
                "agent_id": prepared.get("agent_id"),
                "token": bridge["token"], "remote_host": record["address"],
                "remote_host_name": record.get("name"),
                "remote_ssh_port": record.get("port"),
                "remote_identity": record.get("identity"),
                "bridge_remote_port": remote_port,
                "remote_socket": "/tmp/crow-cli-sessions-%s/%s.sock"
                % (uid, "%s")}
        cwd = prepared["directory"]
        command = prepared["command"]

    def create(reg):
        if reg.find(name):
            reg.remove_session(name)
        session = reg.create_session(
            name, kind="reverse-agent" + ("-local" if local else ""))
        win = reg.add_window(session, name=provider, cwd=cwd,
                             command=None, meta=meta)
        pane = registry_mod.active_pane(win)
        if meta.get("remote_host"):
            win["meta"]["remote_socket"] = meta["remote_socket"] % pane["id"]
            remote_start(remote_record(meta), pane["id"], cwd, command)
        else:
            pane["command"] = command
            spawn_window(win)
        if record:
            saved = find_host(reg, record.get("name"))
            if saved:
                saved["last_used"] = time.time()
        print("%s:%s provider=%s server-dir=%s"
              % (name, win["name"], provider, prepared["directory"]))

    with_registry(create)
    return name


def cmd_reverse_agent(args):
    name = launch_reverse_agent(
        args.provider, args.directory or os.getcwd(),
        name=args.session, host_ref=args.host, local=args.local)
    if args.detached:
        return 0
    return run_attach(name)


# ------------------------------------------------------------------ main
def build_parser():
    parser = argparse.ArgumentParser(
        prog="crow", description="crow-cli: persistent sessions + "
        "reverse agents (tmux/herdr-like)")
    parser.add_argument("--version", action="version",
                        version="crow-cli " + __version__)
    sub = parser.add_subparsers(dest="cmd")

    p = sub.add_parser("new", help="create session (and attach)")
    p.add_argument("-s", "--session")
    p.add_argument("-n", "--window-name", dest="window_name")
    p.add_argument("-c", "--directory")
    p.add_argument("-d", "--detached", action="store_true")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.set_defaults(fn=cmd_new)

    p = sub.add_parser("ls", help="list sessions/windows")
    p.set_defaults(fn=cmd_ls)
    sub.add_parser("list-sessions").set_defaults(fn=cmd_ls)

    p = sub.add_parser("attach", help="attach to a session")
    p.add_argument("-t", "--target")
    p.set_defaults(fn=lambda a: run_attach(a.target))
    sub.add_parser("a").set_defaults(fn=lambda a: run_attach(None))

    p = sub.add_parser("new-window", help="new window in a session")
    p.add_argument("-t", "--target")
    p.add_argument("-n", "--window-name", dest="window_name")
    p.add_argument("-c", "--directory")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.set_defaults(fn=cmd_new_window)

    p = sub.add_parser("list-windows")
    p.add_argument("-t", "--target")
    p.set_defaults(fn=cmd_list_windows)

    p = sub.add_parser("split-window",
                       help="split the active pane (%% left/right, "
                            "\" top/bottom with prefix keys)")
    p.add_argument("-t", "--target")
    p.add_argument("--horizontal", action="store_true",
                   help="side by side (tmux -h / prefix %%)")
    p.add_argument("-v", "--vertical", action="store_true",
                   help="stacked (tmux -v / prefix \")")
    p.add_argument("-c", "--directory")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.set_defaults(fn=cmd_split_window)

    p = sub.add_parser("list-panes")
    p.add_argument("-t", "--target")
    p.set_defaults(fn=cmd_list_windows)
    p = sub.add_parser("select-pane")
    p.add_argument("-t", "--target", required=True)
    p.set_defaults(fn=cmd_select_pane)
    p = sub.add_parser("kill-pane")
    p.add_argument("-t", "--target", required=True)
    p.set_defaults(fn=lambda a: cmd_kill(a, pane=True))

    p = sub.add_parser("kill-session")
    p.add_argument("-t", "--target", required=True)
    p.set_defaults(fn=lambda a: cmd_kill(a, window=False))
    p = sub.add_parser("kill-window")
    p.add_argument("-t", "--target", required=True)
    p.set_defaults(fn=lambda a: cmd_kill(a, window=True))

    p = sub.add_parser("select-window")
    p.add_argument("-t", "--target", required=True)
    p.set_defaults(fn=cmd_select)

    p = sub.add_parser("capture", help="print a window's replay buffer")
    p.add_argument("-t", "--target")
    p.set_defaults(fn=cmd_capture)
    p = sub.add_parser("capture-pane")
    p.add_argument("-t", "--target")
    p.set_defaults(fn=cmd_capture)

    p = sub.add_parser("info", help="print a window's current directory")
    p.add_argument("-t", "--target")
    p.set_defaults(fn=cmd_info)

    p = sub.add_parser("rename-session")
    p.add_argument("-t", "--target")
    p.add_argument("new_name")
    p.set_defaults(fn=lambda a: cmd_rename(
        argparse.Namespace(target=a.target, new_name=a.new_name,
                           window=False)))
    p = sub.add_parser("rename-window")
    p.add_argument("-t", "--target")
    p.add_argument("new_name")
    p.set_defaults(fn=lambda a: cmd_rename(
        argparse.Namespace(target=a.target, new_name=a.new_name,
                           window=True)))

    p = sub.add_parser("hosts", help="list saved reverse-agent hosts")
    p.set_defaults(fn=cmd_hosts)
    p = sub.add_parser("host", help="manage saved hosts")
    host_sub = p.add_subparsers(dest="host_cmd")
    hp = host_sub.add_parser("add")
    hp.add_argument("name", nargs="?",
                    help="저장 이름 또는 user@host (하나만 적어도 됨)")
    hp.add_argument("--address", help="user@host")
    hp.add_argument("--port", type=int)
    hp.add_argument("--identity", help="ssh identity file")
    hp.add_argument("--key", help="키 이름 (crow keys에서 선택)")
    hp.set_defaults(fn=cmd_host_add)
    hp = host_sub.add_parser("rm", help="저장된 호스트 삭제")
    hp.add_argument("name")
    hp.set_defaults(fn=cmd_host_rm)
    hp = host_sub.add_parser("edit", help="저장된 호스트 수정")
    hp.add_argument("name")
    hp.add_argument("--address", help="새 주소 user@host")
    hp.add_argument("--port", type=int)
    hp.add_argument("--default-port", action="store_true",
                    help="포트 지정 해제 (22)")
    hp.add_argument("--key", help="키 이름 (crow keys에서 선택)")
    hp.add_argument("--identity", help="ssh identity file")
    hp.add_argument("--default-key", action="store_true",
                    help="키 지정 해제 (기본 키 자동 탐색)")
    hp.add_argument("--name", dest="rename", help="새 이름")
    hp.set_defaults(fn=cmd_host_edit)
    hp = host_sub.add_parser("check", help="연결 + 키 인증 확인")
    hp.add_argument("name")
    hp.set_defaults(fn=cmd_host_check)
    hp = host_sub.add_parser("disconnect", help="SSH 연결 끊기 (세션 닫기)")
    hp.add_argument("name")
    hp.set_defaults(fn=cmd_host_disconnect)
    hp = host_sub.add_parser("list")
    hp.set_defaults(fn=cmd_hosts)
    p.set_defaults(fn=cmd_hosts)

    p = sub.add_parser("keys", help="SSH 키 목록 (관리 키 + ~/.ssh 발견)")
    p.set_defaults(fn=cmd_keys)
    p = sub.add_parser("key", help="SSH 키 관리 (Crow의 SSH Keys)")
    key_sub = p.add_subparsers(dest="key_cmd")
    kp = key_sub.add_parser("add", help="키 생성 또는 가져오기")
    kp.add_argument("name")
    kp.add_argument("--type", default="ed25519",
                    choices=["ed25519", "rsa"])
    kp.add_argument("--file", help="가져올 개인키 경로")
    kp.add_argument("--passphrase", help="새 키 암호 (기본: 물어봄)")
    kp.set_defaults(fn=cmd_key_add)
    kp = key_sub.add_parser("show", help="지문 + 공개키 표시")
    kp.add_argument("name")
    kp.set_defaults(fn=cmd_key_show)
    kp = key_sub.add_parser("copy", help="공개키를 클립보드에 복사")
    kp.add_argument("name")
    kp.set_defaults(fn=cmd_key_copy)
    kp = key_sub.add_parser("rename", help="관리 키 이름 변경")
    kp.add_argument("name")
    kp.add_argument("new_name")
    kp.set_defaults(fn=cmd_key_rename)
    kp = key_sub.add_parser("rm", help="키 삭제/등록 해제")
    kp.add_argument("name")
    kp.add_argument("--force", action="store_true")
    kp.set_defaults(fn=cmd_key_rm)
    p.set_defaults(fn=cmd_keys)

    p = sub.add_parser("ssh", help="호스트에 SSH 접속 (세션으로 열림)")
    p.add_argument("host", help="저장된 호스트 이름 또는 user@host")
    p.add_argument("-d", "--detached", action="store_true")
    p.set_defaults(fn=cmd_ssh)

    p = sub.add_parser("reverse-agent",
                       help="run an agent CLI on a server, tools on "
                            "this client (Crow's reverse agent)")
    p.add_argument("--host", help="user@server (omit with --local)")
    p.add_argument("--local", action="store_true",
                   help="sandboxed server on this machine (tests/demo)")
    p.add_argument("--provider", default="claude",
                   choices=list(reverse_mod.PROVIDERS))
    p.add_argument("--dir", dest="directory",
                   help="client workspace (default: cwd)")
    p.add_argument("-s", "--session")
    p.add_argument("-d", "--detached", action="store_true")
    p.set_defaults(fn=cmd_reverse_agent)

    p = sub.add_parser("doctor", help="check runtime, sessions, bridges")
    p.set_defaults(fn=cmd_doctor)
    p = sub.add_parser("build", help="build the crow-session daemon")
    p.set_defaults(fn=lambda a: (print(daemon_mod.build_binary()), 0)[1])

    # internal commands (also run on the server) -------------------------
    p = sub.add_parser("agent-tools")
    p.add_argument("--root", required=True)
    p.set_defaults(fn=lambda a: tools_mod.serve_stdio(a.root))
    p = sub.add_parser("agent-bridge")
    p.add_argument("--root", required=True)
    p.add_argument("--token", required=True)
    p.add_argument("--port", type=int, default=0)
    p.set_defaults(fn=lambda a: reverse_mod.Bridge(
        a.root, a.token, port=a.port).serve_forever())
    p = sub.add_parser("agent-proxy")
    p.add_argument("config")
    p.set_defaults(fn=lambda a: _run_proxy(a.config))
    p = sub.add_parser("agent-guard")
    p.set_defaults(fn=lambda a: (print(json.dumps(reverse_mod.guard())), 0)[1])
    p = sub.add_parser("agent-prepare")
    p.set_defaults(fn=_run_prepare)
    p = sub.add_parser("agent-history")
    p.set_defaults(fn=_run_history)
    return parser


def _run_proxy(config_text):
    config = json.loads(config_text)
    return reverse_mod.Proxy(config.get("host", "127.0.0.1"),
                             int(config["port"]), config["token"],
                             root=config.get("root"),
                             agent=config.get("agent")).run()


def _run_prepare(_args):
    request = json.load(sys.stdin)
    try:
        result = reverse_mod.prepare(request)
    except Exception as error:
        eprint(str(error))
        return 1
    print(json.dumps(result))
    return 0


def _run_history(_args):
    request = json.load(sys.stdin)
    print(json.dumps(reverse_mod.history(request), ensure_ascii=False))
    return 0


def cmd_doctor(_args):
    binary = daemon_mod.binary()
    print("daemon: %s (version %s)" % (
        binary, subprocess.run([binary, "--version"], capture_output=True,
                               text=True).stdout.strip()))
    print("runtime root: %s" % daemon_mod.runtime_root())
    print("state: %s" % registry_mod.state_path())
    print("user: %s" % getpass.getuser())
    return cmd_ls(_args)


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "fn", None):
        # Bare `crow`: attach to the last session or create `main`.
        reg = registry_mod.load_registry()
        if reg.data["sessions"]:
            return run_attach(None)
        return cmd_new(argparse.Namespace(
            session="main", window_name=None, directory=None,
            detached=False, command=[]))
    try:
        result = args.fn(args)
    except RuntimeError as error:
        eprint("crow-cli: %s" % error)
        return 1
    return result if isinstance(result, int) else 0


if __name__ == "__main__":
    sys.exit(main())
