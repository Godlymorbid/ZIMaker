"""ZIMaker local web app. Start with 'Start ZIMaker.cmd' (Windows) or: python3 -I app/server.py

Serves the UI on http://127.0.0.1:8765 and runs one conversion job at a time in a child process.
"""
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import stat as statmod
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, APP)
from zc import common as C  # noqa: E402

PORT = 8765
# On a desktop only this computer can reach ZIMaker (127.0.0.1). In a Docker container the window is a browser
# outside the container, so it listens on the container's network instead, and Docker's port mapping decides who
# can reach it (docker-compose.yml publishes it to this computer only).
BIND = (os.environ.get("ZIMAKER_BIND") or "0.0.0.0") if C.DOCKER else "127.0.0.1"
# Other names the window may be opened under in Docker, beyond localhost:8765 (ZIMAKER_HOSTS=nas.lan:8765,…):
# another published port, or another computer's name for this one.
EXTRA_HOSTS = {h.strip().lower() for h in (os.environ.get("ZIMAKER_HOSTS") or "").split(",") if h.strip()} \
    if C.DOCKER else set()
REFUSED = set()  # host names already reported in the log as refused (each once)
SETUP = {"state": "starting", "message": "", "zimcheck": False}
PROCS = {}
QUEUE = []
LOCK = threading.Lock()
SEEN = {"t": time.time() + 90}  # last time the window polled; grace period while it first opens
STARTED = time.time()           # lets the window notice when an updated server has taken over
IDLE_EXIT = 150                 # default seconds without a window (and no job) before the app stops itself (Settings
                                # can change it); not less: a minimised window may only poll once a minute
SERVER = {}


def _numeric(host):
    """Is this Host header a bare address (192.168.1.20:8765, [fd00::2]:8765) or localhost, not another name?"""
    import ipaddress
    name = C._host_of(host)
    if name == "localhost":
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


def busy():
    with LOCK:
        return bool(QUEUE) or any(p.poll() is None for p in PROCS.values())


def watchdog():
    """Stop when the window has been closed for the time set in Settings and no job is running or queued
    (never, with "Keep running", or while sharing, or sending or receiving over Tor, with "Keep running in the
    background")."""
    from zc import onion, settings, share
    while True:
        time.sleep(5)
        try:
            try:
                st = settings.load()
                limit = st["stop_after"]
                background = st["share"]["on"] and st["share"]["background"]
                onion_bg = st["onion"]["background"]
            except Exception:  # noqa: BLE001
                limit, background, onion_bg = IDLE_EXIT, False, False
            # with no window open nothing else notices that sharing stopped by itself: start it again from here
            share.keep_alive()
            onion.keep_alive()
            # (a ZIM being downloaded from someone, or read to be shared, also keeps it running; so does anything
            # going to or from an onion address)
            if limit and time.time() - SEEN["t"] > limit and not busy() and SETUP["state"] != "installing" \
                    and not (background and share.running()) and not (onion_bg and onion.running()) \
                    and share.S["state"] != "installing" and not share.downloading() and not onion.busy():
                print("Window closed and nothing running: stopping ZIMaker.", flush=True)
                SERVER["srv"].shutdown()
                return
        except Exception as e:  # noqa: BLE001  never let the auto-stop die quietly
            print(f"auto-stop check failed: {e}", flush=True)


def setup_thread():
    from zc import deps
    try:
        SETUP.update(state="installing", message="Setting up (first run downloads ~150 MB of libraries)…")
        st = deps.ensure(lambda m: (SETUP.__setitem__("message", m), print(m, flush=True)))
        SETUP.update(state="ready", message="", zimcheck=st["zimcheck"])
    except Exception as e:  # noqa: BLE001
        SETUP.update(state="error", message=f"Setup failed: {e}")


# ---- ZIM viewer: opened archives, a remembered library, search
ZIMS = {}
DOWNLOADS = {}            # download link -> (file, when it was made)
DOWNLOAD_TTL = 12 * 3600  # long enough to resume a big download that was interrupted
LIBRARY = os.path.join(C.HOME, "library.json")


def _library_load():
    try:
        return json.load(open(LIBRARY, encoding="utf-8"))
    except (OSError, ValueError):
        return []


def zim_open(path):
    path = (path or "").strip().strip('"')
    if not path:
        raise RuntimeError("Enter the path of a .zim file.")
    wp = path if path.startswith("/") else C.to_wsl(path)
    if not wp.lower().endswith(".zim") or not os.path.isfile(wp):
        raise RuntimeError(f"No ZIM file at {path}")
    C.use_lib()
    from libzim.reader import Archive
    try:
        a = Archive(wp)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"This isn't a ZIM file ZIMaker can open ({e}).") from e
    zid = hashlib.sha1(os.path.realpath(wp).encode()).hexdigest()[:12]
    ZIMS[zid] = {"archive": a, "path": wp}
    try:
        title = a.get_metadata("Title").decode("utf-8", "replace")
    except (KeyError, RuntimeError):
        title = os.path.splitext(os.path.basename(wp))[0]
    ZIMS[zid]["title"] = title
    shown = path if not wp.startswith(C.UPLOADS) else os.path.basename(wp)
    # uploaded copies aren't kept in the library, and nothing is in private mode
    if not wp.startswith(C.UPLOADS) and not private():
        lib = [x for x in _library_load() if x.get("path") != shown]
        lib.insert(0, {"path": shown, "title": title, "t": time.time()})
        json.dump(lib[:100], open(LIBRARY, "w", encoding="utf-8"))
    return {"id": zid, "title": title, "path": shown, "articles": a.article_count,
            "size": os.path.getsize(wp), "search": bool(a.has_fulltext_index)}


def private():
    from zc import settings
    return settings.load()["private"]


def clear_history():
    """Forget what was made and opened: job folders (with their logs and web addresses), uploaded copies, the
    list of opened ZIMs. Jobs still running or queued are kept. The ZIM files themselves stay where they were saved."""
    with LOCK:
        keep = set(QUEUE) | {j for j, p in PROCS.items() if p.poll() is None}
    in_use = set()
    n = 0
    for jid in (os.listdir(C.JOBS) if os.path.isdir(C.JOBS) else []):
        d = os.path.join(C.JOBS, jid)
        if jid in keep:
            try:
                in_use |= {s.get("path", "") for s in json.load(open(os.path.join(d, "job.json"), encoding="utf-8"))["sources"]}
            except (OSError, ValueError, KeyError):
                pass
            continue
        shutil.rmtree(d, ignore_errors=True)
        n += 1
    for name in (os.listdir(C.UPLOADS) if os.path.isdir(C.UPLOADS) else []):
        d = os.path.join(C.UPLOADS, name)
        if not any(p.startswith(d + os.sep) for p in in_use) and not any(z["path"].startswith(d + os.sep) for z in list(ZIMS.values())):
            shutil.rmtree(d, ignore_errors=True)
    if os.path.exists(LIBRARY):
        os.remove(LIBRARY)
    shutil.rmtree(os.path.join(C.HOME, "peek"), ignore_errors=True)   # "Check links" scratch space
    return n


def proxy_test(p):
    """Fetch the address the outside world sees, through proxy p (from the Settings window, not saved yet)."""
    p = C.clean_proxy(p)
    t = time.time()
    try:
        req = urllib.request.Request("https://check.torproject.org/api/ip", headers=C.UA)
        with C.proxy_opener(p).open(req, timeout=40) as r:
            d = json.load(r)
        return {"ok": True, "ip": d.get("IP", ""), "tor": bool(d.get("IsTor")), "seconds": round(time.time() - t, 1)}
    except Exception as e:  # noqa: BLE001
        why = str(getattr(e, "reason", "") or e)
        out = {"ok": False, "error": why}
        if C.IS_WSL and p["type"] != "off" and p["host"].strip("[]") in ("127.0.0.1", "localhost", "::1") and \
                ("refused" in why.lower() or "timed out" in why.lower()):
            out["wsl_hint"] = True  # a proxy on Windows' own 127.0.0.1 can't be reached from WSL's default network
        if C.DOCKER and p["type"] != "off" and p["host"].strip("[]") in ("127.0.0.1", "localhost", "::1"):
            out["docker_hint"] = True  # 127.0.0.1 is the container itself, not the computer it runs on
        return out


def node_test(kind, p):
    """Is the I2P router or Hyphanet node (from the Settings window, not saved yet) answering? I2P: also fetch a
    well-known I2P site through it, to show the router has joined the network."""
    p = C.clean_i2p(p) if kind == "i2p" else C.clean_ipfs(p) if kind == "ipfs" else C.clean_hyphanet(p)
    gw = {"host": p.get("host", "127.0.0.1"), "port": p["port"]}
    t = time.time()
    try:
        if kind == "ipfs":   # the empty file's CID: answered at once, without fetching anything from the network
            if p["on"]:
                opener, url = C.proxy_opener(C.clean_proxy({}), ipfs=gw), f"http://bafkqaaa.ipfs.localhost:{p['port']}/"
            else:            # the public gateway, through the proxy like every website
                opener, url = C.proxy_opener(C.clean_proxy(dict(C.PROXY))), f"https://bafkqaaa.ipfs.{p['gateway']}/"
        elif kind == "i2p":
            opener = C.proxy_opener(C.clean_proxy({}), i2p=gw)
            url = "http://i2p-projekt.i2p/"
        else:   # the gateway's own start page, directly: answers when the node is running (no network fetch)
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            url = f"http://{'[::1]' if gw['host'] in ('::1', '[::1]') else gw['host']}:{gw['port']}/"
        req = urllib.request.Request(url, headers=C.UA)
        with opener.open(req, timeout=90 if kind == "i2p" else 40 if kind == "ipfs" else 15) as r:
            r.read(2000)
        return {"ok": True, "seconds": round(time.time() - t, 1)}
    except Exception as e:  # noqa: BLE001
        why = str(getattr(e, "reason", "") or e)
        out = {"ok": False, "error": why}
        if kind == "ipfs" and not p["on"] and not isinstance(e, urllib.error.HTTPError):
            # <cid>.ipfs.<gateway> names blocked? Jobs then use gateway/ipfs/<cid>/ instead: test that too
            for g in (p["gateway"],):
                try:
                    with opener.open(urllib.request.Request(f"https://{g}/ipfs/bafkqaaa", headers=C.UA), timeout=40) as r:
                        r.read(2000)
                    return {"ok": True, "seconds": round(time.time() - t, 1),
                            "note": f"only as {g}/ipfs/… (this network blocks {p['gateway']}'s IPFS subdomains), "
                                    "so links that start at a site's root may not work"}
                except Exception:  # noqa: BLE001
                    pass
            out["error"] = (f"couldn't reach the public gateway {p['gateway']} (it may be down or blocked on this "
                            "network). Try another public gateway, or your own IPFS program")
        if "refused" in why.lower() and (kind != "ipfs" or p["on"]):
            out["error"] = (f"nothing answers at {gw['host']}:{p['port']}. Is "
                            + {"i2p": "your I2P router", "ipfs": "IPFS Desktop (or Kubo)"}.get(kind, "Hyphanet")
                            + " running, on that port?")
        if isinstance(e, urllib.error.HTTPError) and kind == "i2p":
            # the router answered (its own error page: site not found yet, router still starting)
            out = {"ok": False, "error": f"the router answered, but couldn't reach the test site yet (HTTP {e.code}). "
                                         "A new router needs a few minutes to join the network.", "router": True}
        if C.IS_WSL and (kind != "ipfs" or p["on"]) and gw["host"].strip("[]") in ("127.0.0.1", "localhost", "::1") and \
                ("refused" in why.lower() or "timed out" in why.lower()):
            out["wsl_hint"] = True
        if C.DOCKER and (kind != "ipfs" or p["on"]) and gw["host"].strip("[]") in ("127.0.0.1", "localhost", "::1"):
            out["docker_hint"] = True
        return out


def forget(path):
    json.dump([x for x in _library_load() if x.get("path") != path], open(LIBRARY, "w", encoding="utf-8"))


def library():
    """ZIMs opened before plus ZIMs ZIMaker made, newest first (only ones that still exist)."""
    seen, out = set(), []
    entries = [(x["path"], x.get("title", "")) for x in _library_load()]
    if os.path.isdir(C.JOBS):
        for jid in sorted(os.listdir(C.JOBS), reverse=True)[:200]:
            try:
                res = json.load(open(os.path.join(C.JOBS, jid, "result.json"), encoding="utf-8"))
            except (OSError, ValueError):
                continue
            entries += [(f["path"], "") for f in res.get("files", [])]
    for path, title in entries:
        if path in seen:
            continue
        seen.add(path)
        try:
            wp = path if path.startswith("/") else C.to_wsl(path)
            st = os.stat(wp)
        except (OSError, subprocess.CalledProcessError):
            continue
        out.append({"path": path, "title": title or os.path.splitext(os.path.basename(wp))[0],
                    "size": st.st_size, "mtime": st.st_mtime})
    out.sort(key=lambda x: -x["mtime"])
    return out[:60]


# ---- peer-to-peer sharing (zc/share.py runs app/share/share.js): the window's Sharing card talks to these
_SHOWN = {}   # a path as this process knows it -> as the window shows it (a Windows path under WSL)


def _shown(p):
    if not p or not C.IS_WSL:
        return p
    if p not in _SHOWN:
        if len(_SHOWN) > 2000:
            _SHOWN.clear()
        _SHOWN[p] = C.to_win(p)
    return _SHOWN[p]


def share_apply(st=None):
    """Start or stop sharing to match Settings."""
    from zc import settings, share
    st = st or settings.load()
    if st["share"]["on"]:
        share.start()
    else:
        share.stop()


def share_status():
    from zc import settings, share
    share.keep_alive()
    st = settings.load()
    out = {"state": share.S["state"], "message": share.S["message"], "on": st["share"]["on"],
           "background": st["share"]["background"], "stop_after": st["stop_after"],
           "proxy": bool(C.PROXY), "docker": C.DOCKER, "wsl": C.IS_WSL}
    if share.S["state"] != "on":
        return out
    try:
        s = share.call("status", timeout=10)
        if s.get("name", "") != st["share"]["name"]:
            share.call("setName", name=st["share"]["name"])
            s["name"] = st["share"]["name"]
    except RuntimeError as e:
        out["error"] = str(e)
        return out
    for f in s.get("files", []):
        f["path"] = _shown(f["path"])
    for d in s.get("downloads", []):
        d["dest"] = _shown(d["dest"])
    for p in s.get("problems", []):
        p["path"] = _shown(p["path"])
    if s.get("hashing"):
        s["hashing"]["path"] = _shown(s["hashing"]["path"])
    s["waiting"] = [_shown(p) for p in s.get("waiting", [])]
    out.update(s)
    return out


def share_action(action, body):
    """One of the Sharing card's buttons. Returns the helper's answer; RuntimeError: what's wrong."""
    from zc import settings, share
    hexid = re.compile(r"[0-9a-f]{64}")
    if action == "share":   # a ZIM from "Your ZIM files" (nothing else) goes into this ZIMaker's library
        p = str(body.get("path", "")).strip()
        if not p or p not in {z["path"] for z in library()}:
            raise RuntimeError("That ZIM file isn't in ZIMaker's list any more.")
        wp = p if p.startswith("/") else C.to_wsl(p)
        if wp.startswith(C.UPLOADS):
            raise RuntimeError("A ZIM you dropped onto the window is only a temporary copy: save it in a folder first.")
        meta = {}
        try:
            C.use_lib()
            from libzim.reader import Archive
            a = Archive(wp)
            for k in ("Title", "Description", "Language"):
                try:
                    meta[k.lower()] = a.get_metadata(k).decode("utf-8", "replace")
                except (KeyError, RuntimeError):
                    pass
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"This isn't a ZIM file ZIMaker can open ({e}).") from e
        return share.call("share", path=wp, title=meta.get("title", ""), description=meta.get("description", ""),
                          language=meta.get("language", ""))
    if action in ("unshare", "forget", "cancel", "retry"):
        i = str(body.get("id", ""))
        if not hexid.fullmatch(i):
            raise RuntimeError("bad id")
        return share.call(action, id=i)
    if action == "follow":
        return share.call("follow", link=str(body.get("link", ""))[:200], timeout=60)
    if action == "unfollow":
        k = str(body.get("key", ""))
        if not hexid.fullmatch(k):
            raise RuntimeError("bad key")
        return share.call("unfollow", key=k)
    if action == "download":   # into the active profile's "Save to folder"
        k, i = str(body.get("key", "")), str(body.get("id", ""))
        if not hexid.fullmatch(k) or not hexid.fullmatch(i):
            raise RuntimeError("bad id")
        st = settings.load()
        folder = str(body.get("folder") or st["profiles"][st["active"]]["output_dir"]).strip()
        try:
            wf = C.to_wsl(folder)
        except Exception:  # noqa: BLE001
            raise RuntimeError(f"Can't save into {folder}") from None
        size = next((x["size"] for f in share.call("status").get("following", []) if f["key"] == k
                     for x in f["items"] if x["id"] == i), 0)
        try:
            os.makedirs(wf, exist_ok=True)
            free = shutil.disk_usage(wf).free
        except OSError as e:
            raise RuntimeError(f"Can't save into {folder} ({e.strerror or e})") from None
        if size and free < size + 200_000_000:
            raise RuntimeError(f"Not enough free space in {folder}: this ZIM needs {size / 1e9:.1f} GB, "
                               f"{free / 1e9:.1f} GB is free.")
        r = share.call("download", key=k, id=i, folder=wf, timeout=90)
        r["dest"] = _shown(r.get("dest", ""))
        return r
    raise RuntimeError("not found")


def _on_shared_download(path, title):
    """A finished download goes at the top of "Your ZIM files" (not in private mode, which keeps no list)."""
    if private():
        return
    shown = _shown(path)
    lib = [x for x in _library_load() if x.get("path") != shown]
    lib.insert(0, {"path": shown, "title": title or os.path.splitext(os.path.basename(path))[0], "t": time.time()})
    json.dump(lib[:100], open(LIBRARY, "w", encoding="utf-8"))


# ---- OnionShare-style sharing over Tor (zc/onion.py on zc/tor.py): the window's "OnionShare (Tor)" card
def _receive_folder(st):
    """Where uploads go: the folder set in the card, or "Received over Tor" in the active profile's output folder."""
    f = st["onion"]["receive"]["folder"]
    if f:
        return f
    base = st["profiles"][st["active"]]["output_dir"] or C.default_output()
    return base.rstrip("\\/") + ("\\" if re.match(r"[A-Za-z]:", base) else "/") + "Received over Tor"


def onion_apply(st=None):
    """Start, change or stop sending and receiving to match Settings (and start Tor again if the proxy changed)."""
    from zc import onion, settings
    st = st or settings.load()
    onion.proxy_changed()
    o = st["onion"]
    titles = {z["path"]: z["title"] for z in library()}
    pairs = []
    for p in o["send"]["files"]:   # ZIM files only (never a temporary copy dropped onto the window)
        try:
            wp = p if p.startswith("/") else C.to_wsl(p)
        except Exception:  # noqa: BLE001
            continue
        if not wp.startswith(C.UPLOADS) and onion.is_zim(wp):
            pairs.append((wp, titles.get(p, "")))
    files = onion.send_files(pairs)
    try:
        folder = C.to_wsl(_receive_folder(st))
    except Exception:  # noqa: BLE001
        folder = ""
    onion.apply({"on": o["send"]["on"] and bool(files), "public": o["send"]["public"],
                 "persistent": o["send"]["persistent"], "files": files},
                {"on": o["receive"]["on"] and bool(folder), "public": o["receive"]["public"],
                 "persistent": o["receive"]["persistent"], "folder": folder, "convert": o["receive"]["convert"]})


def onion_status():
    from zc import onion, settings, tor
    onion.keep_alive()
    st = settings.load()
    s = onion.status()
    s.update(settings=st["onion"], receive_folder=_receive_folder(st), docker=C.DOCKER, wsl=C.IS_WSL,
             proxy="tor" if tor.proxy_is_tor() else "other" if C.PROXY else "", stop_after=st["stop_after"])
    for f in s["send"]["files"]:
        f["path"] = _shown(f["path"])
    s["receive"]["folder"] = _shown(s["receive"]["folder"])
    for u in s["receive"]["uploads"]:
        for f in u["files"]:
            f["path"] = _shown(f["path"])
    for f in s["fetches"]:
        f["folder"] = _shown(f["folder"])
        f["others"] = [_shown(p) for p in f["others"]]
        for it in f["items"]:
            it["path"] = _shown(it["path"])
    return s


def onion_action(action, body):
    """One of the OnionShare card's buttons. RuntimeError: what's wrong."""
    from zc import onion, settings
    st = settings.load()
    if action == "fetch":   # download from an OnionShare (or ZIMaker) address, into the output folder
        folder = str(body.get("folder") or st["profiles"][st["active"]]["output_dir"]).strip()
        try:
            wf = C.to_wsl(folder)
            os.makedirs(wf, exist_ok=True)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"Can't save into {folder} ({getattr(e, 'strerror', None) or e})") from None
        f = onion.fetch(str(body.get("address", ""))[:300], str(body.get("key", ""))[:100], wf)
        return {"id": f.id, "folder": _shown(f.folder)}
    if action in ("cancel", "remove", "convert"):
        f = onion.FETCHES.get(str(body.get("id", "")))
        if not f:
            raise RuntimeError("That download isn't in the list any more.")
        if action == "cancel":
            f.cancelled = True
            return {"ok": True}
        if action == "remove":
            if f.state in ("starting", "listing", "downloading"):
                raise RuntimeError("Cancel it first.")
            onion.FETCHES.pop(f.id, None)
            return {"ok": True}
        from zc import formats
        paths = [p for p in f.info()["others"] if os.path.isfile(p) and formats.kind(os.path.basename(p)) != "unsupported"]
        if not paths:
            raise RuntimeError("None of the other files can be made into a ZIM.")
        prof = st["profiles"][st["active"]]
        try:
            return {"job": new_job({"paths": paths, "mode": prof["mode"], "combine": True,
                                    "output_dir": prof["output_dir"], "profile": st["active"]})}
        except ValueError as e:
            raise RuntimeError(str(e)) from None
    if action == "new_address":
        kind = body.get("kind")
        if kind not in onion.SERVICES:
            raise RuntimeError("bad kind")
        onion.SERVICES[kind].new_address()
        return {"ok": True}
    raise RuntimeError("not found")


def _on_onion_files(paths, origin, convert):
    """Files that arrived over Tor: ZIMs go at the top of "Your ZIM files"; for an upload, with "make ZIMs" on, the
    other files become one new job (one ZIM per upload), with the active profile's options. Returns the job ids."""
    from zc import formats, onion, settings
    others = []
    for p in paths:
        if onion.is_zim(p):
            title = ""
            try:   # its own title, not its file name (the ZIM came from someone else: never mind if it can't be read)
                C.use_lib()
                from libzim.reader import Archive
                title = C.clip(Archive(p).get_metadata("Title").decode("utf-8", "replace"), 200)
            except Exception:  # noqa: BLE001
                pass
            _on_shared_download(p, title)
        elif formats.kind(os.path.basename(p)) != "unsupported":
            others.append(p)
    if not (convert and others):
        return []
    st = settings.load()
    prof = st["profiles"][st["active"]]
    try:
        return [new_job({"paths": others, "mode": prof["mode"], "combine": True, "output_dir": prof["output_dir"],
                         "profile": st["active"]})]
    except ValueError as e:
        print(f"Files received over Tor couldn't be queued: {e}", flush=True)
        return []


def zim_search(zid, q, kind):
    z = ZIMS.get(zid)
    if not z:
        return {"error": "This ZIM isn't open any more."}
    q = q.strip()
    if not q:
        return {"items": []}
    C.use_lib()
    a = z["archive"]
    # libzim 4 renamed getResults/getEstimatedMatches to snake_case, and full-text results became objects with .path
    def results(s, n):
        return [r if isinstance(r, str) else r.path for r in (getattr(s, "get_results", None) or s.getResults)(0, n)]
    try:
        if kind == "suggest":
            from libzim.suggestion import SuggestionSearcher
            paths, total = results(SuggestionSearcher(a).suggest(q), 12), None
        else:
            if not a.has_fulltext_index:
                return {"error": "This ZIM has no full-text index; try the title suggestions instead.", "items": []}
            from libzim.search import Query, Searcher
            s = Searcher(a).search(Query().set_query(q))
            total, paths = (getattr(s, "get_estimated_matches", None) or s.getEstimatedMatches)(), results(s, 50)
    except Exception as e:  # noqa: BLE001
        return {"error": f"Search failed ({e})", "items": []}
    items = []
    for p in paths:
        try:
            items.append({"path": p, "title": a.get_entry_by_path(p).title or p})
        except KeyError:
            pass
    return {"items": items, "total": total}


def classify(line):
    """('ia', item id) | ('lib', url) | ('web', url) | (None, error message) for one line of the links box."""
    from zc import ia, library
    s = line.strip()
    key = C.hyphanet_key(s)   # USK@…, freenet:…, or a link to the node's gateway: a Hyphanet freesite
    if key:
        return "web", C.hyphanet_url(key)
    ref = C.ipfs_ref(s)       # ipfs://, ipns://, a CID, or a link to any IPFS gateway
    if ref:
        url = C.ipfs_url(ref)
        return ("web", url) if url else (None, C.IPFS_NEEDS_NODE)
    if re.match(r"https?://", s, re.I):
        host = urllib.parse.urlsplit(s).netloc.lower()
        if host.endswith("archive.org") and ia.item_id(s):
            return "ia", ia.item_id(s)
        if library.detect(s):   # Gutenberg, Standard Ebooks, Wikisource, OpenStax, LibriVox, IIIF (or a blocked library)
            return "lib", s
        return "web", s
    # bare text: a domain like example.com/page is a website; anything else an archive.org item ID
    if re.fullmatch(r"[\w-]+(\.[\w-]+)*\.([A-Za-z]{2,24}|i2p)(/\S*)?", s, re.I) and not s.lower().startswith("archive.org"):
        # onion and I2P sites rarely use https
        url = ("http://" if C.is_onion("http://" + s) or C.is_i2p("http://" + s) else "https://") + s
        return ("lib" if library.detect(url) else "web"), url
    if s.lower().startswith("archive.org/") and ia.item_id("https://" + s):
        return "ia", ia.item_id("https://" + s)
    if ia.item_id(s):
        return "ia", ia.item_id(s)
    return None, "Not a web address or archive.org item"


_SUMMARY = {}   # job id -> (its files' sizes and times, what was read from them): finished jobs never change


def _sig(path):
    try:
        s = os.stat(path)
        return s.st_mtime_ns, s.st_size
    except OSError:
        return None


def job_summary(jid, with_log=True):
    """What the window shows for a job. Runs for every job on every poll (every 2 seconds), so the job's files are
    only read again when they changed, and its log only when the window shows it."""
    d = os.path.join(C.JOBS, jid)
    sig = tuple(_sig(os.path.join(d, n)) for n in ("job.json", "state.json", "result.json", "log.txt"))
    if sig[0] is None:
        _SUMMARY.pop(jid, None)
        return None
    hit = _SUMMARY.get(jid)
    if not hit or hit[0] != sig or (with_log and hit[1]["log"] is None):
        try:
            job = json.load(open(os.path.join(d, "job.json"), encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return None
        st = {}
        if sig[1]:
            try:
                st = json.load(open(os.path.join(d, "state.json"), encoding="utf-8"))
            except Exception:  # noqa: BLE001
                pass
        res = None
        if sig[2]:
            try:
                res = json.load(open(os.path.join(d, "result.json"), encoding="utf-8"))
            except Exception:  # noqa: BLE001
                pass
        log = None
        if with_log:
            log = ""
            try:
                with open(os.path.join(d, "log.txt"), "rb") as f:  # only the end
                    f.seek(max(0, (sig[3] or (0, 0))[1] - 48_000))
                    lines = f.read().decode("utf-8", "replace").splitlines(keepends=True)
                log = "".join(ln for ln in lines[-200:] if not ln.startswith("Traceback") and not ln.startswith("  File"))
            except OSError:
                pass
        hit = (sig, {"id": jid, "created": job.get("created", 0), "label": job.get("label", ""),
                     "status": st.get("status", "queued"), "stage": st.get("stage", "Waiting…"),
                     "done": st.get("done"), "total": st.get("total"), "result": res, "log": log})
        _SUMMARY[jid] = hit
    out = dict(hit[1])
    # whether it's really running depends on this server's processes and queue, so that part is never remembered
    p = PROCS.get(jid)
    if out["status"] == "running" and (p is None or p.poll() is not None) and out["result"] is None:
        out["status"] = "interrupted"
    if jid in QUEUE:
        out["status"] = "queued"
    out["log"] = (out["log"] or "") if with_log else ""
    return out


def new_job(body):
    """Queue a job from the window's options (or the watched folder's). Returns its id; ValueError: what's wrong."""
    sources = []
    for line in body.get("links", "").splitlines():
        if line.strip():
            kind, val = classify(line)
            if kind == "ia":
                sources.append({"type": "ia", "id": val})
            elif kind == "web":
                sources.append({"type": "web", "url": val, "name": val})
            elif kind == "lib":
                sources.append({"type": "lib", "url": val, "name": val})
            else:
                raise ValueError(f"{line.strip()}: {val}")
    for f in body.get("files", []):
        # an uploaded copy: exactly one level inside the uploads folder (the runner removes that folder afterwards)
        path = os.path.realpath(str(f.get("path", "")) if isinstance(f, dict) else "")
        if os.path.dirname(os.path.dirname(path)) != os.path.realpath(C.UPLOADS) or not os.path.isfile(path):
            raise ValueError("bad file")
        sources.append({"type": "file", "path": path, "name": f.get("name")})
    for p in body.get("paths", []):
        try:
            wp = C.to_wsl(str(p))
        except Exception:  # noqa: BLE001  wslpath rejects some odd strings
            raise ValueError(f"File not found: {p}") from None
        if not os.path.exists(wp):
            raise ValueError(f"File not found: {p}")
        sources.append({"type": "file", "path": wp, "name": os.path.basename(wp)})
    edit_opts = None
    if isinstance(body.get("edit"), dict):   # "Edit": a changed copy of one ZIM
        from zc import edit
        e = body["edit"]
        p = str(e.get("path") or "")
        try:
            wp = p if p.startswith("/") else C.to_wsl(p)
        except Exception:  # noqa: BLE001
            raise ValueError(f"No ZIM file at {p}") from None
        if not wp.lower().endswith(".zim") or not os.path.isfile(wp):
            raise ValueError(f"No ZIM file at {p}")
        edit_opts = edit.clean_options(e)
        if edit_opts["icon"]:   # an uploaded picture: exactly one level inside the uploads folder
            ip = os.path.realpath(edit_opts["icon"])
            if os.path.dirname(os.path.dirname(ip)) != os.path.realpath(C.UPLOADS) or not os.path.isfile(ip):
                raise ValueError("bad icon file")
            edit_opts["icon"] = ip
        if not (edit_opts["title"] or edit_opts["description"] or edit_opts["language"] or edit_opts["icon"]
                or edit_opts["media"] or edit_opts["images"] != "keep" or edit_opts["clean"] or edit_opts["remove"]):
            raise ValueError("Nothing to change: choose at least one change.")
        if sources:
            raise ValueError("Edit a ZIM on its own, not together with other sources.")
        sources.append({"type": "zimedit", "path": wp, "name": os.path.basename(wp)})
    zims = body.get("zims") or []
    if zims:   # "Combine into one ZIM": ZIM files only
        if sources:
            raise ValueError("Combine ZIM files on their own, not together with other sources.")
        for p in zims:
            p = str(p)
            try:
                wp = p if p.startswith("/") else C.to_wsl(p)
            except Exception:  # noqa: BLE001
                raise ValueError(f"No ZIM file at {p}") from None
            if not wp.lower().endswith(".zim") or not os.path.isfile(wp):
                raise ValueError(f"No ZIM file at {p}")
            sources.append({"type": "zim", "path": wp, "name": os.path.basename(wp)})
        if len({os.path.realpath(s["path"]) for s in sources}) < 2:
            raise ValueError("Choose at least two different ZIM files to combine.")
    if not sources:
        raise ValueError("Add at least one web address or file.")
    out_dir = str(body.get("output_dir") or "").strip()
    if not out_dir:
        raise ValueError("Choose an output folder.")
    try:
        max_pages = max(1, min(int(body.get("max_pages") or 300), 50000))
    except (TypeError, ValueError):
        raise ValueError("The page limit must be a number.") from None
    jid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    d = os.path.join(C.JOBS, jid)
    os.makedirs(d)
    label = ("Combine: " if zims else "Edit: " if edit_opts else "") + ", ".join((s.get("name") or s.get("id")) for s in sources)
    from zc import settings
    st = settings.load()
    pname = body.get("profile") if body.get("profile") in st["profiles"] else st["active"]
    prof = st["profiles"][pname]
    job = {"sources": sources, "mode": body.get("mode", "pictures"), "combine": bool(body.get("combine")),
           "title": body.get("title", ""), "output_dir": out_dir, "created": time.time(),
           "label": C.clip(label, 120), "profile": pname, **({"edit": edit_opts} if edit_opts else {}), "neutral_names": st["neutral_names"],
           "quality": prof["quality"], "sensitivity": prof["sensitivity"],
           # from the watched folder, with "delete each file after its ZIM is made" on
           "delete_sources": bool(body.get("delete_sources")),
           "web": {"max_pages": max_pages,
                   "scope": body.get("scope") if body.get("scope") in ("section", "page") else "site",
                   "media": bool(prof.get("web_media")),
                   # the main screen's checkbox; the profile's setting if the window didn't send one
                   "scripts": bool(body["scripts"] if "scripts" in body else prof.get("web_scripts"))}}
    json.dump(job, open(os.path.join(d, "job.json"), "w", encoding="utf-8"))
    C.Log(d).stage("Waiting in queue", status="queued")
    with LOCK:
        QUEUE.append(jid)
    return jid


def rerun_job(jid):
    """Queue a copy of an earlier job with the same sources and options (Retry / Run again). Returns the new id."""
    try:
        old = json.load(open(os.path.join(C.JOBS, jid, "job.json"), encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError("That job's details are gone (cleared from the history).") from None
    for s in old.get("sources", []):
        if s.get("type") in ("file", "zim", "zimedit") and not os.path.exists(s.get("path", "")):
            uploaded = os.path.realpath(s.get("path", "")).startswith(os.path.realpath(C.UPLOADS) + os.sep)
            raise ValueError(f"{s.get('name') or 'A file'} isn't there any more"
                             + (" (uploaded copies are removed after a job): add the file again." if uploaded else "."))
    new = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    d = os.path.join(C.JOBS, new)
    os.makedirs(d)
    job = dict(old, created=time.time(), delete_sources=False)   # never deletes anything when run again by hand
    json.dump(job, open(os.path.join(d, "job.json"), "w", encoding="utf-8"))
    C.Log(d).stage("Waiting in queue", status="queued")
    with LOCK:
        QUEUE.append(new)
    return new


# ---- watched folder: new files that appear in it become ZIMs, with the active profile's options
WATCH = {"error": "", "folder": "", "sizes": {}}
WATCH_STATE = os.path.join(C.HOME, "watch.json")   # what was already there: hashes only, no file names
PARTIAL = (".crdownload", ".part", ".partial", ".tmp", ".download", ".opdownload", ".aria2", ".!ut")


WATCH_VERSION = 2   # v1 keys included the modified time: an old file merely touched (re-synced, say) looked new


def _file_key(path, st):
    return hashlib.sha1(f"{path}|{st.st_size}".encode()).hexdigest()[:20]


def watch_once():
    """One look at the watched folder; queues a job for each finished new file. Called every few seconds."""
    from zc import formats, settings
    st = settings.load()
    w = st["watch"]
    if not w["on"] or not w["folder"]:
        WATCH.update(error="", folder="")
        return []
    folder = C.to_wsl(w["folder"])
    if not os.path.isdir(folder):
        WATCH.update(error=f"The watched folder doesn't exist: {w['folder']}", folder="")
        return []
    WATCH.update(error="", folder=w["folder"])
    fid = hashlib.sha1(os.path.realpath(folder).encode()).hexdigest()[:20]
    state = WATCH.get("state")   # kept in memory: this thread is the only one that writes the file
    if state is None:
        try:
            state = json.load(open(WATCH_STATE, encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        WATCH["state"] = state
    names = [n for n in os.listdir(folder) if not n.startswith(".") and not n.lower().endswith(PARTIAL)]
    files = {}
    for n in names:
        p = os.path.join(folder, n)
        try:
            s = os.stat(p)   # one look per file: on a Windows folder each one is a round trip
        except OSError:
            continue
        if statmod.S_ISREG(s.st_mode):
            files[p] = (n, s, _file_key(p, s))
    if state.get("folder") != fid or state.get("v") != WATCH_VERSION:
        # a newly watched folder: what's already in it stays as it is, only files added from now on are converted
        state = WATCH["state"] = {"v": WATCH_VERSION, "folder": fid, "seen": sorted(k for _, _, k in files.values())}
        json.dump(state, open(WATCH_STATE, "w", encoding="utf-8"))
        return []
    before = set(state.get("seen", []))
    present = {k for _, _, k in files.values()}
    seen, queued = before & present, []   # forget files that are gone; never drop one that's still there
    for p, (n, s, k) in files.items():
        if k in seen:
            continue
        if WATCH["sizes"].get(p) != s.st_size:  # still downloading? wait until its size holds still for a look
            WATCH["sizes"][p] = s.st_size
            continue
        WATCH["sizes"].pop(p, None)
        seen.add(k)
        if formats.kind(n) == "unsupported" or n.lower().endswith(".zim"):
            continue
        prof = st["profiles"][st["active"]]
        try:
            queued.append(new_job({"paths": [p], "mode": prof["mode"], "combine": True, "output_dir": prof["output_dir"],
                                   "profile": st["active"], "delete_sources": w["delete"]}))
        except ValueError:
            pass
    if seen != before:
        state["seen"] = sorted(seen)
        json.dump(state, open(WATCH_STATE, "w", encoding="utf-8"))
    return queued


def watcher():
    while True:
        time.sleep(5)
        try:
            watch_once()
        except Exception as e:  # noqa: BLE001  keep watching
            WATCH["error"] = f"Watching the folder failed: {e}"


def scheduler():
    """Runs the queued jobs one at a time. A job is taken off the queue and started under the lock, so it's never in
    neither place (Cancel, Remove and Clear history see it either waiting or running)."""
    while True:
        time.sleep(1)
        with LOCK:
            running = any(p.poll() is None for p in list(PROCS.values()))
            if running or not QUEUE or SETUP["state"] != "ready":
                continue
            jid = QUEUE.pop(0)
            d = os.path.join(C.JOBS, jid)
            try:
                with open(os.path.join(d, "runner.out"), "w") as out:
                    PROCS[jid] = subprocess.Popen([sys.executable, "-I", os.path.join(APP, "zc", "runner.py"), d],
                                                  stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
            except OSError as e:  # its folder was removed meanwhile, or it couldn't start: skip it, keep scheduling
                print(f"job {jid} couldn't start: {e}", flush=True)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")  # the browser keeps no copies of jobs, settings or ZIM pages
        super().end_headers()

    def _json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            body = {}
        return body if isinstance(body, dict) else {}

    def _guard(self, changes):
        """Only ZIMaker's own window may use it. Other web pages open in the same browser can also send requests to
        127.0.0.1, so: the Host must be this server (a renamed host is someone else's page), and anything that changes
        something must carry X-ZIMaker, a header other sites' pages can't add without permission this server never
        gives (it answers no preflight requests)."""
        port = self.server.server_address[1]
        host = (self.headers.get("Host") or "").lower()
        origin = self.headers.get("Origin")
        ok_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"} | EXTRA_HOSTS
        # (a name added for Docker may be served over https by a reverse proxy in front)
        ok_origins = {"http://" + h for h in ok_hosts} | {"https://" + h for h in EXTRA_HOSTS}
        if C.DOCKER and host not in ok_hosts and _numeric(host):
            # In Docker the window is opened by the computer's address (http://192.168.1.20:8765), on whatever
            # port was published. A page that renames a host to get in arrives under its own *name*, never under
            # a bare address, so an address is let in; the request must then come from that same address.
            ok_hosts, ok_origins = {host}, {"http://" + host, "https://" + host}
        if host not in ok_hosts or (origin and origin.lower() not in ok_origins) or \
                (changes and self.headers.get("X-ZIMaker") != "1"):
            msg = "Not allowed: this request didn't come from ZIMaker's own window."
            if C.DOCKER and host not in ok_hosts:
                # opened under a name ZIMaker doesn't know (a NAS's remote-access link, a reverse proxy): say which,
                # in the browser and in the container's log, so it can be added
                msg += (f" It was opened as {host or '(no name)'}; if that is how you open ZIMaker, add"
                        f" ZIMAKER_HOSTS={host} to the container's environment (see Docker in README.md).")
                if host not in REFUSED:
                    REFUSED.add(host)
                    print(f"Refused a window opened as {host!r} (from {origin or 'no origin'}): add"
                          f" ZIMAKER_HOSTS={host} to the container's environment if that is you.", flush=True)
            self._json({"error": msg}, 403)
            return False
        return True

    def do_GET(self):
        if not self._guard(False):
            return
        u = urllib.parse.urlparse(self.path)
        if u.path in ("/", "/index.html"):
            b = open(os.path.join(APP, "ui.html"), "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif u.path == "/api/ping":
            # the launcher checks this just before opening a window, and viewer windows send it to stay open:
            # either way someone is about to use the app, so don't stop
            SEEN["t"] = time.time()
            self._json({"ok": True, "started": STARTED})
        elif u.path == "/api/settings":
            from zc import settings
            self._json(settings.load())
        elif u.path == "/api/tools":
            from zc import tools
            self._json(tools.status())
        elif u.path == "/viewer":
            self._file(os.path.join(APP, "viewer.html"), "text/html; charset=utf-8")
        elif u.path == "/api/zim/library":
            self._json({"items": library()})
        elif u.path == "/api/share":
            self._json(share_status())
        elif u.path == "/api/onion":
            self._json(onion_status())
        elif re.fullmatch(r"/api/zim/\w+/info", u.path):
            # the viewer asks for the title here rather than carrying it in its address (which the browser remembers)
            z = ZIMS.get(u.path.split("/")[3])
            self._json({"title": z["title"], "private": private()} if z else {"error": "This ZIM isn't open any more."},
                       200 if z else 404)
        elif u.path.startswith("/api/zim/") and u.path.endswith("/search"):
            zid = u.path.split("/")[3]
            q = urllib.parse.parse_qs(u.query)
            self._json(zim_search(zid, (q.get("q") or [""])[0], (q.get("kind") or ["full"])[0]))
        elif u.path.startswith("/download/"):
            self._send_download(u.path.split("/")[2] if u.path.count("/") == 2 else "")
        elif u.path.startswith("/zim/"):
            parts = u.path.split("/", 3)
            self._send_zim(parts[2] if len(parts) > 2 else "", urllib.parse.unquote(parts[3]) if len(parts) > 3 else "")
        elif u.path == "/api/update":
            from zc import update
            force = urllib.parse.parse_qs(u.query).get("force") == ["1"]
            self._json(update.check(force))
        elif u.path == "/api/status":
            SEEN["t"] = time.time()
            ids = (sorted(os.listdir(C.JOBS), reverse=True) if os.path.isdir(C.JOBS) else [])[:30]
            q = urllib.parse.parse_qs(u.query, keep_blank_values=True)   # "logs=" (none open) isn't "no list"
            # logs only for the jobs whose log is open in the window (an older window sends no list: all of them)
            logs = set((q.get("logs") or [""])[0].split(",")) if "logs" in q else None
            jobs = [j for j in (job_summary(i, logs is None or i in logs) for i in ids) if j]
            for gone in set(_SUMMARY) - set(ids):
                _SUMMARY.pop(gone, None)
            self._json({"setup": SETUP, "jobs": jobs, "default_output": DEFAULTS.get("output", ""),
                        "windows": C.IS_WSL, "docker": C.DOCKER, "watch": {"folder": WATCH["folder"], "error": WATCH["error"]},
                        "downloads": DEFAULTS.get("downloads", "")})
        else:
            self._json({"error": "not found"}, 404)

    def _file(self, path, ctype):
        b = open(path, "rb").read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _send_download(self, token):
        """A whole ZIM file as a download (see /api/download). Byte ranges let the browser resume a big one."""
        hit = DOWNLOADS.get(token)
        if not hit or time.time() - hit[1] > DOWNLOAD_TTL or not os.path.isfile(hit[0]):
            b = (b"<!DOCTYPE html><meta charset=utf-8><p style='font-family:sans-serif'>This download link has"
                 b" expired. Press Download in ZIMaker again.</p>")
            self.send_response(404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        path = hit[0]
        total = os.path.getsize(path)
        start, end, code = 0, total - 1, 200
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
        if m and total and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)) if m.group(2) else total - 1, total - 1)
            else:
                start = max(0, total - int(m.group(2)))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            code = 206
        name = os.path.basename(path)
        plain = re.sub(r'[^A-Za-z0-9._ -]', "_", name)
        self.send_response(code)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition",
                         f"attachment; filename=\"{plain}\"; filename*=UTF-8''{urllib.parse.quote(name)}")
        self.send_header("Content-Length", str(end - start + 1 if total else 0))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("X-Content-Type-Options", "nosniff")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.end_headers()
        left = end - start + 1 if total else 0
        try:
            with open(path, "rb") as f:
                f.seek(start)
                while left > 0:
                    chunk = f.read(min(left, 1 << 20))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_zim(self, zid, zpath):
        """Serve one entry of an opened ZIM. Scripts inside ZIM content are switched off (CSP sandbox), so a
        saved website can't reach ZIMaker's own controls; byte ranges let audio and video seek."""
        z = ZIMS.get(zid)
        if not z:
            return self._json({"error": "This ZIM isn't open any more. Open it again from ZIMaker."}, 404)
        a = z["archive"]
        try:
            if not zpath:
                e = a.main_entry
            else:
                e = a.get_entry_by_path(zpath)
            if e.is_redirect:
                e = e.get_redirect_entry()
                if e.path != zpath:
                    self.send_response(302)
                    self.send_header("Location", f"/zim/{zid}/" + urllib.parse.quote(e.path))
                    self.end_headers()
                    return
            item = e.get_item()
        except KeyError:
            b = b"<!DOCTYPE html><meta charset=utf-8><p style='font-family:sans-serif'>This page isn't in the ZIM file.</p>"
            self.send_response(404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        data = item.content
        total = item.size
        start, end, code = 0, total - 1, 200
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
        if m and total:
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)) if m.group(2) else total - 1, total - 1)
            else:
                start = max(0, total - int(m.group(2) or 0))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.end_headers()
                return
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", item.mimetype or "application/octet-stream")
        self.send_header("Content-Length", str(end - start + 1 if total else 0))
        self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        # no scripts (sandbox), and nothing loaded from the internet: a remote picture or font would tell the
        # network what is being read (links still open, in the browser, when clicked)
        self.send_header("Content-Security-Policy", "default-src 'self' 'unsafe-inline' data: blob:; "
                                                    "sandbox allow-same-origin allow-popups allow-popups-to-escape-sandbox")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if total:
            # in pieces, without copying: a player asks for "from here to the end" of a video and then hangs up
            # after a few MB, so the rest is never copied
            view = memoryview(data)[start:end + 1]
            try:
                for i in range(0, len(view), 1 << 20):
                    self.wfile.write(view[i:i + (1 << 20)])
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_PUT(self):
        if not self._guard(True):
            return
        u = urllib.parse.urlparse(self.path)
        if u.path != "/api/upload":
            return self._json({"error": "not found"}, 404)
        from zc import formats
        name = os.path.basename(urllib.parse.parse_qs(u.query).get("name", ["upload"])[0])
        if formats.kind(name) == "unsupported" and not name.lower().endswith(".zim"):
            return self._json({"error": formats.why_unsupported(name)}, 400)
        d = os.path.join(C.UPLOADS, uuid.uuid4().hex[:12])
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, name)
        left = int(self.headers.get("Content-Length") or 0)
        with open(path, "wb") as f:
            while left > 0:
                chunk = self.rfile.read(min(left, 1 << 20))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        self._json({"path": path, "name": name, "size": os.path.getsize(path)})

    def do_POST(self):
        if not self._guard(True):
            return
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/inspect":
            from zc import ia, web
            out = []
            for line in self._body().get("text", "").splitlines():
                if not line.strip():
                    continue
                kind, val = classify(line)
                try:
                    if kind == "ia":
                        info = ia.inspect(val)
                        err = ("Borrow-only item: archive.org doesn't allow downloading it" if info["restricted"]
                               else "" if info["books"] or info.get("audio") else "No OCR text in this item")
                        if not info["books"] and info.get("audio") and not err:
                            info["title"] += " (audiobook)"
                        out.append({"input": line, "kind": "ia", "title": info["title"], "error": err,
                                    "books": [{"title": b["title"], "scans_gb": round(b["archive_size"] / 1e9, 2)}
                                              for b in info["books"]]})
                    elif kind == "lib":
                        from zc import library as booklib   # not "library": that name is the list of ZIMs here
                        out.append({"input": line, "kind": "lib", "title": booklib.describe(val), "error": ""})
                    elif kind == "web":
                        p = web.peek(val)
                        err = "" if p["html"] else "This address isn't a web page"
                        out.append({"input": line, "kind": "web", "title": p["title"], "error": err})
                    else:
                        out.append({"input": line, "error": val})
                except Exception as e:  # noqa: BLE001
                    msg = str(e)
                    if kind == "web" and ("urlopen" in msg or "timed out" in msg or "Errno" in msg):
                        msg = "Couldn't reach this website"
                    out.append({"input": line, "error": msg})
            return self._json({"items": out})
        if u.path == "/api/jobs":
            body = self._body()
            body.pop("delete_sources", None)   # deleting originals is only for the watched folder, never a web request
            try:
                return self._json({"id": new_job(body)})
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
            except Exception as e:  # noqa: BLE001
                return self._json({"error": f"Couldn't start the job: {e}"}, 400)
        m = re.fullmatch(r"/api/jobs/([\w-]+)/rerun", u.path)
        if m:
            try:
                return self._json({"id": rerun_job(m.group(1))})
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
        m = re.fullmatch(r"/api/jobs/([\w-]+)/(cancel|delete)", u.path)
        if m:
            jid, act = m.groups()
            with LOCK:
                if jid in QUEUE:
                    QUEUE.remove(jid)
            p = PROCS.get(jid)
            if p and p.poll() is None:
                os.killpg(p.pid, signal.SIGTERM)
            d = os.path.join(C.JOBS, jid)
            if act == "cancel" and os.path.isdir(d):
                C.Log(d).stage("Cancelled", status="cancelled")
                shutil.rmtree(os.path.join(d, "work"), ignore_errors=True)
            if act == "delete":
                shutil.rmtree(d, ignore_errors=True)
            return self._json({"ok": True})
        if u.path == "/api/settings":
            from zc import settings
            st = settings.save(self._body())
            share_apply(st)
            onion_apply(st)
            return self._json(st)
        m = re.fullmatch(r"/api/share/(\w+)", u.path)
        if m:
            try:
                return self._json(share_action(m.group(1), self._body()) or {"ok": True})
            except RuntimeError as e:
                return self._json({"error": str(e)}, 400)
        m = re.fullmatch(r"/api/onion/(\w+)", u.path)
        if m:
            try:
                return self._json(onion_action(m.group(1), self._body()) or {"ok": True})
            except RuntimeError as e:
                return self._json({"error": str(e)}, 400)
        if u.path == "/api/zim/open":
            try:
                return self._json(zim_open(self._body().get("path", "")))
            except Exception as e:  # noqa: BLE001
                return self._json({"error": str(e)}, 400)
        if u.path == "/api/zim/overview":   # for the Edit panel: details, contents, folders that could be removed
            try:
                p = str(self._body().get("path", ""))
                wp = p if p.startswith("/") else C.to_wsl(p)
                if not wp.lower().endswith(".zim") or not os.path.isfile(wp):
                    raise RuntimeError(f"No ZIM file at {p}")
                from zc import edit
                return self._json(edit.overview(wp))
            except Exception as e:  # noqa: BLE001
                return self._json({"error": str(e)}, 400)
        if u.path == "/api/proxy/test":
            return self._json(proxy_test(self._body().get("proxy")))
        if u.path in ("/api/i2p/test", "/api/hyphanet/test", "/api/ipfs/test"):
            return self._json(node_test(u.path.split("/")[2], self._body().get("node")))
        if u.path == "/api/history/clear":
            return self._json({"ok": True, "removed": clear_history()})
        if u.path == "/api/zim/forget":
            forget(self._body().get("path", ""))
            return self._json({"ok": True})
        if u.path == "/api/update/apply":
            from zc import update
            if busy():
                return self._json({"busy": True})
            try:
                return self._json(update.apply())
            except Exception as e:  # noqa: BLE001
                return self._json({"error": f"The update couldn't be downloaded: {e}"}, 500)
        if u.path == "/api/quit":
            if C.DOCKER:   # a container is stopped from outside (and would be started again by its restart policy)
                return self._json({"error": "In Docker, stop ZIMaker with: docker compose stop"}, 400)
            if busy() and not self._body().get("force"):
                return self._json({"busy": True})
            with LOCK:
                QUEUE.clear()
                procs = list(PROCS.items())
            for jid, p in procs:
                if p.poll() is None:
                    os.killpg(p.pid, signal.SIGTERM)
                    C.Log(os.path.join(C.JOBS, jid)).stage("Cancelled (ZIMaker was closed)", status="cancelled")
            self._json({"ok": True})
            threading.Thread(target=lambda: (time.sleep(0.5), SERVER["srv"].shutdown()), daemon=True).start()
            return
        if u.path == "/api/download":
            # a ZIM ZIMaker made or opened (the library's list, nothing else), saved by the browser: in Docker the
            # file is on another machine. The browser gets a short-lived link that names no path, so its download
            # history doesn't record where things are kept.
            p = str(self._body().get("path", "")).strip()
            if not p or p not in {z["path"] for z in library()}:
                return self._json({"error": "That ZIM file isn't in ZIMaker's list any more."}, 400)
            wp = p if p.startswith("/") else C.to_wsl(p)
            now = time.time()
            for t in [t for t, (_, at) in DOWNLOADS.items() if now - at > DOWNLOAD_TTL]:
                DOWNLOADS.pop(t, None)
            token = secrets.token_urlsafe(18)
            DOWNLOADS[token] = (wp, now)
            return self._json({"url": f"/download/{token}"})
        if u.path == "/api/open":
            # only ever a folder, or a ZIM file's folder: never anything that could be run or opened in a program
            p = str(self._body().get("path", "")).strip()
            try:
                wp = C.to_wsl(p) if p else ""
            except Exception:  # noqa: BLE001
                wp = ""
            if not wp or not (os.path.isdir(wp) or (wp.lower().endswith(".zim") and os.path.isfile(wp))):
                return self._json({"error": "That folder doesn't exist."}, 400)
            C.open_folder(p)
            return self._json({"ok": True})
        self._json({"error": "not found"}, 404)


DEFAULTS = {}


class _DualStack(ThreadingHTTPServer):
    """Listens on IPv6 and IPv4 at once: some NAS systems pass requests on to a container over IPv6."""
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def _server():
    if BIND in ("0.0.0.0", "::"):
        try:
            return _DualStack(("::", PORT), H)
        except OSError as e:
            if e.errno == errno.EADDRINUSE:
                raise
            # no IPv6 in this container: IPv4 only
    return ThreadingHTTPServer((BIND, PORT), H)


def main():
    os.makedirs(C.JOBS, exist_ok=True)
    os.makedirs(C.UPLOADS, exist_ok=True)
    try:
        srv = _server()
    except OSError:
        print(f"ZIMaker already seems to be running: open http://127.0.0.1:{PORT}")
        return
    SERVER["srv"] = srv
    DEFAULTS["output"] = C.default_output()
    # suggested folder to watch: the user's Downloads
    DEFAULTS["downloads"] = "/watch" if C.DOCKER else (C.windows_profile() + "\\Downloads") \
        if C.IS_WSL and C.windows_profile() else os.path.expanduser("~/Downloads")
    if C.DOCKER:   # say so now, not when the first job fails: a mounted folder the container's user can't write to
        for d in (C.HOME, DEFAULTS["output"]):
            if not os.access(d, os.W_OK):
                print(f"WARNING: ZIMaker can't write to {d}. Check the owner of the folder mounted there "
                      "(see PUID/PGID in docker-compose.yml).", flush=True)
    threading.Thread(target=setup_thread, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    if not C.DOCKER:   # a container keeps running without a window: it is stopped from outside
        threading.Thread(target=watchdog, daemon=True).start()
    threading.Thread(target=watcher, daemon=True).start()
    if private():  # private mode: also catches anything left behind if ZIMaker didn't stop normally last time
        clear_history()
    from zc import onion, share
    share.ON_DOWNLOADED.append(_on_shared_download)
    share_apply()
    onion.ON_FILES.append(_on_onion_files)
    try:
        onion_apply()
    except Exception as e:  # noqa: BLE001  never stop ZIMaker from starting
        print(f"OnionShare couldn't start: {e}", flush=True)
    # stopped from outside (WSL shutting down, the system, Ctrl+C): still clean up below
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=srv.shutdown, daemon=True).start())
    print(f"ZIMaker is running at http://127.0.0.1:{PORT}" + (" (inside its container)" if C.DOCKER else ""), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        share.stop()   # it also stops by itself if ZIMaker ends without this (its input closes)
        onion.stop_all()   # so does Tor (it watches this process)
        if private():
            with LOCK:
                procs = list(PROCS.values())
            for p in procs:  # cancelled jobs: wait until they've exited, so their folders can go too
                try:
                    p.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    p.kill()
            clear_history()


if __name__ == "__main__":
    main()
