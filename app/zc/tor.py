"""ZIMaker's own Tor, for OnionShare-style sharing (zc/onion.py): one tor program that sending, receiving and
downloading all use, started when one of them needs it and stopped when none does.

It's the Linux distribution's tor (Settings → Optional tools), run by ZIMaker with its own settings:
  - a SOCKS port on 127.0.0.1, which ZIMaker downloads from onion addresses through;
  - a control port on 127.0.0.1 with a random password (only its hash is written down; the password itself is only
    in this process), which ZIMaker uses to publish its onion addresses and to give Tor the private keys of
    addresses it downloads from;
  - its own data folder (~/.zimaker/onion/tor), so it connects faster the next time;
  - ZIMaker's proxy, if one is set in Settings: Tor then reaches the Tor network through it.
It stops by itself if ZIMaker ends without stopping it (Tor watches ZIMaker's process).
"""
import base64
import hashlib
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time

from . import common as C

DIR = os.path.join(C.HOME, "onion")
DATA = os.path.join(DIR, "tor")
LOG = os.path.join(DIR, "tor.log")

S = {"state": "off", "progress": 0, "message": "", "socks": 0, "control": 0}   # off | starting | on | error
_P = {"proc": None, "password": "", "lock": threading.Lock(), "users": set()}


def find():
    """The tor program, or None. ZIMAKER_TOR overrides (for testing)."""
    p = os.environ.get("ZIMAKER_TOR")
    if p and os.path.isfile(p):
        return p
    from . import tools
    return tools.find("tor")


def private_dir(path):
    """A folder only this account can read (Tor's data, onion keys)."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _hash_password(password):
    """Tor's HashedControlPassword for `password` (what `tor --hash-password` prints, without putting the password
    on a command line where other programs could see it): RFC 2440 iterated and salted SHA-1, 65536 bytes."""
    salt, indicator = os.urandom(8), 0x60
    count = (16 + (indicator & 15)) << ((indicator >> 4) + 6)
    data = salt + password.encode()
    h = hashlib.sha1()
    while count > 0:
        h.update(data[:count])
        count -= len(data)
    return "16:" + (salt + bytes([indicator]) + h.digest()).hex().upper()


def _q(v):
    """A torrc value: as it is, or quoted (with escapes) if it has spaces or special characters."""
    v = str(v)
    if re.fullmatch(r'[^\s"\\#]+', v):
        return v
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def proxy_is_tor():
    """Whether ZIMaker's proxy (Settings) is itself Tor: Tor Browser's or the Tor service's SOCKS port."""
    p = C.PROXY
    return bool(p and p.get("type") == "socks5" and str(p.get("port")) in ("9150", "9050"))


def _proxy_lines():
    """ZIMaker's proxy (Settings), for Tor's own connections to the Tor network. Not when that proxy is Tor: Tor
    doesn't run through another Tor (exit relays refuse connections back into the Tor network), so then it connects
    directly, and the OnionShare card says so and asks first."""
    p = C.PROXY
    if not p or p.get("type") not in ("http", "socks5") or C._proxy_problem(p) or proxy_is_tor():
        return []
    hp = f"{p['host']}:{p['port']}"
    if p["type"] == "socks5":
        out = [f"Socks5Proxy {hp}"]
        if p["user"]:
            out += [f"Socks5ProxyUsername {_q(p['user'])}", f"Socks5ProxyPassword {_q(p['password'] or ' ')}"]
        return out
    out = [f"HTTPSProxy {hp}"]
    if p["user"]:
        out.append(f"HTTPSProxyAuthenticator {_q(p['user'] + ':' + p['password'])}")
    return out


def _reader(proc):
    with open(LOG, "a", encoding="utf-8", errors="replace") as log:
        for line in proc.stdout:
            log.write(line)
            log.flush()
            m = re.search(r"Bootstrapped (\d+)%[^:]*: (.*)", line)
            if m:
                S["progress"] = int(m.group(1))
                S["message"] = m.group(2).strip()
                if S["progress"] >= 100 and S["state"] == "starting":
                    S.update(state="on", message="")
            elif "[err]" in line:
                S["message"] = line.split("[err]", 1)[1].strip()
    with _P["lock"]:
        if _P["proc"] is proc:
            _P["proc"] = None
            if S["state"] != "off":
                S.update(state="error", message=S["message"] or "Tor stopped unexpectedly (see onion/tor.log in "
                                                                 "ZIMaker's data folder).")


def start(user):
    """Start Tor if it isn't running; `user` names who needs it (send, receive, fetch), so it stops when none do.
    Returns at once: S["state"] becomes "on" once Tor has connected (usually 10-60 seconds)."""
    with _P["lock"]:
        _P["users"].add(user)
        if _P["proc"] is not None and _P["proc"].poll() is None:
            return
        exe = find()
        if not exe:
            S.update(state="error", message="Tor isn't installed: see ⚙ Settings → Optional tools.")
            return
        private_dir(DIR)
        private_dir(DATA)
        password = secrets.token_hex(24)
        socks, control = _free_port(), _free_port()
        proxy = _proxy_lines()
        torrc = os.path.join(DIR, "torrc")
        with open(os.open(torrc, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            f.write("\n".join([
                f"DataDirectory {_q(DATA)}",
                # ExtendedErrors: a SOCKS error says *why* an onion address couldn't be reached (no such address,
                # private key missing or wrong, ...), so the window can say so
                f"SocksPort 127.0.0.1:{socks} ExtendedErrors",
                f"ControlPort 127.0.0.1:{control}",
                f"HashedControlPassword {_hash_password(password)}",
                "Log notice stdout",
                # if ZIMaker ends without stopping Tor (killed, crashed), Tor stops too
                f"__OwningControllerProcess {os.getpid()}",
                *proxy,
                "",
            ]))
        open(LOG, "a").close()
        try:
            proc = subprocess.Popen([exe, "-f", torrc, "--ignore-missing-torrc"], stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True,
                                    encoding="utf-8", errors="replace",
                                    **({} if os.name == "nt" else {"start_new_session": True}))
        except OSError as e:
            S.update(state="error", message=f"Tor couldn't be started ({e}).")
            return
        _P.update(proc=proc, password=password, proxy=proxy)
        S.update(state="starting", progress=0, message="Connecting to the Tor network…", socks=socks, control=control)
        threading.Thread(target=_reader, args=(proc,), daemon=True).start()


def proxy_changed():
    """Tor is running, but not with the proxy that Settings now say (onion.proxy_changed() then starts it again)."""
    with _P["lock"]:
        return _P["proc"] is not None and _P["proc"].poll() is None and _P.get("proxy") != _proxy_lines()


def release(user):
    """`user` no longer needs Tor; it stops when nobody does."""
    with _P["lock"]:
        _P["users"].discard(user)
        if _P["users"]:
            return
        proc = _P["proc"]
        _P["proc"] = None
        S.update(state="off", progress=0, message="", socks=0, control=0)
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def stop_all():
    with _P["lock"]:
        _P["users"].clear()
    release("")


def users():
    with _P["lock"]:
        return set(_P["users"])


def wait_ready(timeout=240, cancelled=lambda: False):
    """Block until Tor has connected; RuntimeError if it can't."""
    t = time.time()
    while time.time() - t < timeout:
        if S["state"] == "on":
            return
        if S["state"] in ("error", "off"):
            raise RuntimeError(S["message"] or "Tor isn't running.")
        if cancelled():
            raise RuntimeError("Cancelled.")
        time.sleep(0.5)
    raise RuntimeError("Tor couldn't connect to the Tor network in time"
                       + (f" (it got as far as: {S['message']})" if S["message"] else "")
                       + ". Is this computer online? Is its clock right?")


class Controller:
    """A connection to Tor's control port. An onion address made on it lasts as long as the connection does."""

    def __init__(self, timeout=60):
        if S["state"] not in ("starting", "on") or not S["control"]:
            raise RuntimeError("Tor isn't running.")
        self.sock = socket.create_connection(("127.0.0.1", S["control"]), timeout=timeout)
        self.f = self.sock.makefile("rb")
        self.events = []         # asynchronous events ("650 …" lines) that arrived while waiting for a reply
        self.lock = threading.Lock()
        try:
            self.command(f'AUTHENTICATE "{_P["password"]}"')
        except BaseException:
            self.close()
            raise

    def _line(self):
        line = self.f.readline(65536)
        if not line:
            raise RuntimeError("Tor closed the control connection.")
        return line.decode("utf-8", "replace").rstrip("\r\n")

    def read_event(self):
        """The next asynchronous event line (blocking)."""
        if self.events:
            return self.events.pop(0)
        line = self._line()
        while line.startswith("650-"):   # a multi-line event: only its last line is kept
            line = self._line()
        return line

    def command(self, cmd):
        """Send one command; returns its reply lines (without the status codes). RuntimeError if Tor says no."""
        if "\r" in cmd or "\n" in cmd:
            raise RuntimeError("bad control command")
        with self.lock:
            self.sock.sendall(cmd.encode() + b"\r\n")
            out = []
            while True:
                line = self._line()
                if line.startswith("650"):
                    if line[3] == "-":
                        while line[3] != " ":
                            line = self._line()
                    self.events.append(line)
                    continue
                if len(line) < 4:
                    raise RuntimeError(f"Tor sent an unexpected reply: {line!r}")
                if line[3] == "+":   # data follows, up to a line with a single dot
                    out.append(line[4:])
                    while True:
                        d = self._line()
                        if d == ".":
                            break
                        out.append(d)
                    continue
                out.append(line[4:])
                if line[3] == " ":
                    if not line.startswith("25"):
                        raise RuntimeError(f"Tor said: {line[4:]}")
                    return out

    def close(self):
        # shutdown() first: it wakes a thread waiting in read_event() (closing the reader under it would instead
        # wait for that read to finish, which may be never)
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        for x in (self.f, self.sock):
            try:
                x.close()
            except (OSError, ValueError):
                pass


def add_client_key(onion, key):
    """Let Tor open the private onion address `onion` (56 letters, without .onion) with its private key: the 52
    letters and digits OnionShare shows (base32), which Tor's control port wants as base64."""
    onion, key = onion.lower(), key.strip().upper()
    if not re.fullmatch(r"[a-z2-7]{56}", onion):
        raise RuntimeError("That isn't an onion address.")
    if not re.fullmatch(r"[A-Z2-7]{52}", key):
        raise RuntimeError("That private key doesn't look right: it's 52 letters and digits (A–Z and 2–7).")
    b64 = base64.b64encode(base64.b32decode(key + "====")).decode()
    c = Controller()
    try:
        c.command(f"ONION_CLIENT_AUTH_ADD {onion} x25519:{b64}")
    finally:
        c.close()


def socks_opener():
    """A urllib opener that goes through this Tor, and nowhere else."""
    if S["state"] != "on":
        raise RuntimeError("Tor isn't connected yet.")
    return C.proxy_opener(C.clean_proxy({"type": "socks5", "host": "127.0.0.1", "port": S["socks"]}))


def installed():
    return bool(find())


def remove_data():
    """Forget Tor's cached network information (it downloads it again next time)."""
    shutil.rmtree(DATA, ignore_errors=True)
