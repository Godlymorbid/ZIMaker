"""Peer-to-peer sharing of ZIM files (⚙ Settings → Sharing, and the Sharing card).

The sharing itself is app/share/share.js, run with Node.js (the Holepunch libraries it uses are JavaScript). This
module installs what it needs the first time sharing is turned on, starts it, and passes the window's requests to it:
  - Node.js: the computer's own, if it is version 20 or newer; otherwise the official build from nodejs.org,
    checked against nodejs.org's published SHA-256, unpacked into share-runtime/node.
  - the libraries: exactly the versions in app/share/package-lock.json, each checked against the lockfile's SHA-512,
    unpacked into share-runtime/modules. No npm and no install scripts are run.
share.js keeps its own state (the library's keys, what is shared and followed, unfinished downloads) in ~/.zimaker/share.
"""
import base64
import hashlib
import io
import json
import os
import platform
import re
import shutil
import subprocess
import tarfile
import threading
import time
import urllib.request

from . import common as C

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(APP, "share")
# In Docker the libraries for jobs are part of the image (RUNTIME), but these are fetched later: keep them in the volume
BASE = os.path.join(C.HOME if C.DOCKER else C.RUNTIME, "share-runtime")
NODE_DIR = os.path.join(BASE, "node")
MODULES = os.path.join(BASE, "modules")
STATE_DIR = os.path.join(C.HOME, "share")
LOG = os.path.join(STATE_DIR, "share.log")
NODE_LINE = "latest-v24.x"      # Node.js 24 LTS
NODE_MIN = 20

# off | installing | starting | on | error
S = {"state": "off", "message": "", "link": ""}
_LOCK = threading.Lock()
_P = {"proc": None, "seq": 0, "pending": {}, "started": 0.0, "restarts": 0, "want": False}
ON_DOWNLOADED = []   # callbacks(path, title) for a finished download


def _log(msg):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg.rstrip() + "\n")
        if os.path.getsize(LOG) > 2_000_000:   # keep the last part only
            with open(LOG, "rb") as f:
                f.seek(-500_000, 2)
                tail = f.read()
            with open(LOG, "wb") as f:
                f.write(tail)
    except OSError:
        pass


# ---------------------------------------------------------------- Node.js and the libraries

def _node_version(exe):
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20).stdout.strip()
        m = re.match(r"v(\d+)\.", out)
        return int(m.group(1)) if m else 0
    except (OSError, subprocess.SubprocessError):
        return 0


def node_path():
    """The node program to use: ZIMAKER_NODE, then the one ZIMaker downloaded, then the computer's own (if new enough)."""
    for exe in (os.environ.get("ZIMAKER_NODE"), os.path.join(NODE_DIR, "bin", "node"), shutil.which("node")):
        if exe and os.path.isfile(exe) and _node_version(exe) >= NODE_MIN:
            return exe
    return None


def _safe_extract(tar, dest, strip):
    """Unpack a tar into dest, dropping the first `strip` folders of each name. Refuses names that would land
    outside dest, and links that point outside it."""
    dest = os.path.realpath(dest)
    for m in tar.getmembers():
        parts = m.name.split("/")[strip:]
        if not parts or parts == [""]:
            continue
        target = os.path.realpath(os.path.join(dest, *parts))
        if not (target == dest or target.startswith(dest + os.sep)):
            raise RuntimeError(f"bad name in download: {m.name}")
        if m.isdir():
            os.makedirs(target, exist_ok=True)
        elif m.isfile():
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with tar.extractfile(m) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
            os.chmod(target, 0o755 if m.mode & 0o111 else 0o644)
        elif m.issym():
            link = os.path.realpath(os.path.join(os.path.dirname(target), m.linkname))
            if not link.startswith(dest + os.sep):
                raise RuntimeError(f"bad link in download: {m.name}")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.lexists(target):
                os.remove(target)
            os.symlink(m.linkname, target)
        # anything else (hard links, devices) isn't in these downloads and isn't unpacked


def _install_node(log):
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower())
    if not arch:
        raise RuntimeError(f"no Node.js build for this computer ({platform.machine()})")
    base = f"https://nodejs.org/dist/{NODE_LINE}/"
    sums = C.get_text(base + "SHASUMS256.txt", timeout=60)
    m = re.search(rf"^([0-9a-f]{{64}})\s+(node-v[\d.]+-linux-{arch}\.tar\.xz)$", sums, re.M)
    if not m:
        raise RuntimeError("couldn't find a Node.js download")
    digest, name = m.groups()
    log(f"Downloading {name} for sharing (about 30 MB)…")
    os.makedirs(BASE, exist_ok=True)
    dest = os.path.join(BASE, name)
    for x in (dest, dest + ".ok"):
        if os.path.exists(x):
            os.remove(x)
    C.download(base + name, dest)
    h = hashlib.sha256()
    with open(dest, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    if h.hexdigest() != digest:
        os.remove(dest)
        raise RuntimeError("the Node.js download was damaged (its checksum doesn't match)")
    tmp = NODE_DIR + ".new"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    with tarfile.open(dest) as t:
        _safe_extract(t, tmp, 1)
    for x in (dest, dest + ".ok"):
        if os.path.exists(x):
            os.remove(x)
    shutil.rmtree(NODE_DIR, ignore_errors=True)
    os.replace(tmp, NODE_DIR)


def _lock_hash():
    with open(os.path.join(SRC, "package-lock.json"), "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _modules_ok():
    try:
        with open(os.path.join(MODULES, ".installed"), encoding="ascii") as f:
            return f.read().strip() == _lock_hash()
    except OSError:
        return False


def _install_modules(log):
    """Install the packages listed in package-lock.json, as the lockfile pins them (no npm needed)."""
    lock = json.load(open(os.path.join(SRC, "package-lock.json"), encoding="utf-8"))
    pkgs = [(k, v) for k, v in lock.get("packages", {}).items() if k.startswith("node_modules/") and not v.get("dev")]
    osname = "linux"
    cpu = {"x86_64": "x64", "aarch64": "arm64"}.get(platform.machine(), platform.machine())
    tmp = MODULES + ".new"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    log(f"Installing the sharing libraries ({len(pkgs)} small packages)…")
    for i, (key, p) in enumerate(pkgs):
        def fits(field, val):
            allowed = p.get(field)
            if not allowed:
                return True
            yes = [a for a in allowed if not a.startswith("!")]
            return val not in [a[1:] for a in allowed if a.startswith("!")] and (not yes or val in yes)
        if p.get("optional") and not (fits("os", osname) and fits("cpu", cpu)):
            continue
        url, integrity = p.get("resolved", ""), p.get("integrity", "")
        if not url.startswith("https://registry.npmjs.org/") or not integrity.startswith("sha512-"):
            raise RuntimeError(f"unexpected source for {key} in package-lock.json")
        req = urllib.request.Request(url, headers=C.UA)
        with urllib.request.urlopen(req, timeout=120) as r:
            data = r.read()
        if base64.b64encode(hashlib.sha512(data).digest()).decode() != integrity[7:]:
            raise RuntimeError(f"the download of {key} was damaged (its checksum doesn't match)")
        target = os.path.join(tmp, *key.split("/"))
        os.makedirs(target, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
            _safe_extract(t, target, 1)
        if i % 20 == 19:
            log(f"Installing the sharing libraries ({i + 1} of {len(pkgs)})…")
    with open(os.path.join(tmp, ".installed"), "w", encoding="ascii") as f:
        f.write(_lock_hash())
    shutil.rmtree(MODULES, ignore_errors=True)
    os.replace(tmp, MODULES)


def ensure(log=print):
    """Node.js and the libraries, installed if they're missing or out of date. Returns the node program."""
    exe = node_path()
    if not exe:
        _install_node(log)
        exe = node_path()
        if not exe:
            raise RuntimeError("Node.js was downloaded but doesn't run on this computer")
    if not _modules_ok():
        _install_modules(log)
    return exe


# ---------------------------------------------------------------- the running helper

def _reader(proc):
    for line in proc.stdout:
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if "seq" in m:
            with _LOCK:
                w = _P["pending"].pop(m["seq"], None)
            if w:
                w["answer"] = m
                w["event"].set()
            continue
        ev = m.get("event")
        if ev == "ready":
            S.update(state="on", message="", link=m.get("link", ""))
            _P["restarts"] = 0
        elif ev == "downloaded":
            _log(f"downloaded {m.get('path')}")
            for cb in ON_DOWNLOADED:
                try:
                    cb(m.get("path", ""), m.get("title", ""))
                except Exception as e:  # noqa: BLE001
                    _log(f"after a download: {e}")
        elif ev == "fatal":
            S.update(state="error", message=f"Sharing couldn't start: {m.get('error')}")
            _log("fatal: " + str(m.get("error")))
        elif ev == "log":
            _log(str(m.get("message", "")))
    # stdout closed: the helper stopped
    with _LOCK:
        for w in _P["pending"].values():
            w["answer"] = {"ok": False, "error": "Sharing stopped."}
            w["event"].set()
        _P["pending"].clear()
        if _P["proc"] is proc:
            _P["proc"] = None
            if _P["want"] and S["state"] != "error":
                S.update(state="error", message="Sharing stopped unexpectedly (see share.log in ZIMaker's data folder).")


def _start_thread():
    try:
        S.update(state="installing", message="Getting sharing ready…")
        exe = ensure(lambda msg: (S.__setitem__("message", msg), _log(msg)))
        if not _P["want"]:
            S.update(state="off", message="")
            return
        S.update(state="starting", message="Joining the network…")
        os.makedirs(STATE_DIR, exist_ok=True)
        err = open(LOG, "a", encoding="utf-8")
        proc = subprocess.Popen([exe, os.path.join(SRC, "share.js"), MODULES, STATE_DIR],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, text=True, encoding="utf-8",
                                bufsize=1, cwd=STATE_DIR, start_new_session=True)
        err.close()
        with _LOCK:
            _P.update(proc=proc, started=time.time())
        threading.Thread(target=_reader, args=(proc,), daemon=True).start()
    except Exception as e:  # noqa: BLE001
        S.update(state="error", message=f"Sharing couldn't be set up: {e}")
        _log(f"setup failed: {e}")


def start():
    """Start sharing (in the background: the first time downloads Node.js and the libraries)."""
    _P["want"] = True
    with _LOCK:
        if _P["proc"] is not None or S["state"] in ("installing", "starting"):
            return
    threading.Thread(target=_start_thread, daemon=True).start()


def stop():
    _P["want"] = False
    with _LOCK:
        proc = _P["proc"]
        _P["proc"] = None
    S.update(state="off", message="", link="")
    if proc and proc.poll() is None:
        try:
            proc.stdin.write(json.dumps({"cmd": "stop"}) + "\n")
            proc.stdin.flush()
            proc.wait(timeout=8)
        except Exception:  # noqa: BLE001
            proc.kill()


def keep_alive():
    """Called on every status poll: start sharing again if it stopped by itself (up to 3 times in a row)."""
    if _P["want"] and S["state"] == "error" and _P["proc"] is None and _P["restarts"] < 3 \
            and time.time() - _P["started"] > 30:
        _P["restarts"] += 1
        _log("starting sharing again")
        S.update(state="off")
        start()


def running():
    """Is sharing on and working, or about to be (being set up, starting, or due to be started again)?"""
    return _P["want"] and (S["state"] in ("installing", "starting", "on")
                           or (S["state"] == "error" and _P["restarts"] < 3))


def call(cmd, timeout=30, **args):
    """Ask the helper to do something; returns its answer or raises RuntimeError with its message."""
    with _LOCK:
        proc = _P["proc"]
        if proc is None or proc.poll() is not None or S["state"] != "on":
            raise RuntimeError("Sharing isn't on." if S["state"] in ("off", "error")
                               else "Sharing is still starting; try again in a moment.")
        _P["seq"] += 1
        seq = _P["seq"]
        w = {"event": threading.Event(), "answer": None}
        _P["pending"][seq] = w
        try:
            proc.stdin.write(json.dumps({"seq": seq, "cmd": cmd, "args": args}) + "\n")
            proc.stdin.flush()
        except OSError:
            _P["pending"].pop(seq, None)
            raise RuntimeError("Sharing stopped.") from None
    if not w["event"].wait(timeout):
        with _LOCK:
            _P["pending"].pop(seq, None)
        raise RuntimeError("Sharing didn't answer in time.")
    a = w["answer"]
    if not a.get("ok"):
        raise RuntimeError(a.get("error") or "failed")
    return a.get("result")


def downloading():
    """Is anything being downloaded or read for sharing? (ZIMaker then doesn't stop itself when the window closes.)"""
    if S["state"] != "on":
        return False
    try:
        st = call("status", timeout=5)
    except RuntimeError:
        return False
    return any(not d.get("error") for d in st.get("downloads", [])) or bool(st.get("hashing") or st.get("waiting"))
