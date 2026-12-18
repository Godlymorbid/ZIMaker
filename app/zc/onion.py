"""OnionShare-style sharing over Tor, on ZIMaker's own Tor (zc/tor.py).

  Send      ZIM files offered at an onion address. Whoever has the address (and, unless it's public, its private
            key) opens it in Tor Browser and downloads them, as from an OnionShare share.
  Receive   An onion address people upload files to from Tor Browser, as with OnionShare's "Receive files". What
            arrives is saved in a folder; ZIMs go into Your ZIM files and other files can be made into ZIMs.
  Fetch     Download what someone shares at an OnionShare address (or at another ZIMaker's), through Tor.

Addresses and private keys are the kind OnionShare makes: a v3 onion address plus, unless it's public, a Tor client
authorization key (52 letters and digits) that Tor Browser asks for. Without that key Tor can't even find the
address. ZIMaker serves the pages itself, from a small web server only Tor can reach, rather than running OnionShare:
that way big ZIMs are offered as they are, with downloads that can resume, instead of being copied into a zip or
gzip file first, and uploads of any size are written straight to disk.
"""
import base64
import html
import json
import os
import re
import shutil
import socketserver
import threading
import time
import unicodedata
import urllib.parse
import uuid
import zipfile
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import common as C
from . import tor

DIR = tor.DIR
CHUNK = 256 * 1024
ZIM_MAGIC = b"ZIM\x04"
KEEP_FREE = 300_000_000          # never fill the disk: uploads and downloads stop with this much space left
ON_FILES = []                    # callbacks(paths, origin, convert): files that arrived ("upload" or "fetch")


# ---------------------------------------------------------------- keys
_P25519 = 2 ** 255 - 19


def _x25519(k, u):
    """X25519 (RFC 7748): the scalar k times the curve point u, both 32 bytes, little-endian."""
    k = bytearray(k)
    k[0] &= 248
    k[31] &= 127
    k[31] |= 64
    k = int.from_bytes(k, "little")
    x1 = int.from_bytes(u, "little") & ((1 << 255) - 1)
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    p = _P25519
    for t in range(254, -1, -1):
        kt = (k >> t) & 1
        if swap ^ kt:
            x2, x3, z2, z3 = x3, x2, z3, z2
        swap = kt
        a, b = (x2 + z2) % p, (x2 - z2) % p
        aa, bb = a * a % p, b * b % p
        e = (aa - bb) % p
        c, d = (x3 + z3) % p, (x3 - z3) % p
        da, cb = d * a % p, c * b % p
        x3, z3 = (da + cb) ** 2 % p, x1 * (da - cb) ** 2 % p
        x2, z2 = aa * bb % p, e * (aa + 121665 * e) % p
    if swap:
        x2, z2 = x3, z3
    return (x2 * pow(z2, p - 2, p) % p).to_bytes(32, "little")


def _b32(b):
    return base64.b32encode(b).decode().rstrip("=")


def new_client_keys():
    """A Tor client-authorization key pair, as OnionShare makes them: (private, public), each 52 characters of
    base32. The private one is what Tor Browser asks for; the public one goes to Tor with the onion address."""
    priv = bytearray(os.urandom(32))
    priv[0] &= 248
    priv[31] &= 127
    priv[31] |= 64
    return _b32(bytes(priv)), _b32(_x25519(bytes(priv), (9).to_bytes(32, "little")))


def _keys_path(kind):
    return os.path.join(DIR, f"{kind}-address.json")


def _load_keys(kind, persistent):
    """The saved address keys (persistent: the same address every time), or {} for a new address."""
    path = _keys_path(kind)
    if not persistent:
        forget_address(kind)
        return {}
    try:
        k = json.load(open(path, encoding="utf-8"))
        return k if isinstance(k, dict) and str(k.get("service", "")).startswith("ED25519-V3:") else {}
    except (OSError, ValueError):
        return {}


def _save_keys(kind, keys):
    tor.private_dir(DIR)
    path = _keys_path(kind)
    with open(os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(keys, f)
    os.replace(path + ".tmp", path)


def forget_address(kind):
    try:
        os.remove(_keys_path(kind))
    except OSError:
        pass


# ---------------------------------------------------------------- small helpers
def hsize(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1000
    return ""


def safe_name(n, fallback="file"):
    """A file name from someone else (an upload, a share) made safe to save: no folders, no control or reserved
    characters, not hidden, not too long (also on a Windows drive under WSL)."""
    n = unicodedata.normalize("NFC", str(n or "")).replace("\\", "/").split("/")[-1]
    n = re.sub(r'[\x00-\x1f\x7f<>:"|?*]', "_", n).strip().lstrip(".").strip()
    n = n.rstrip(". ")
    if not n:
        n = fallback
    if len(n.encode()) > 200:
        stem, ext = os.path.splitext(n)
        ext = ext[:20]
        n = stem.encode()[:200 - len(ext.encode())].decode("utf-8", "ignore") + ext
    if re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?", n):
        n = "_" + n
    return n


def unique_path(folder, name):
    p = os.path.join(folder, name)
    stem, ext = os.path.splitext(name)
    i = 2
    while os.path.exists(p):
        p = os.path.join(folder, f"{stem} ({i}){ext}")
        i += 1
    return p


def is_zim(path):
    try:
        with open(path, "rb") as f:
            return f.read(4) == ZIM_MAGIC
    except OSError:
        return False


def _free(folder):
    try:
        return shutil.disk_usage(folder).free
    except OSError:
        return 0


def _notify(paths, origin, convert):
    out = []
    for cb in ON_FILES:
        try:
            out += cb(paths, origin, convert) or []
        except Exception as e:  # noqa: BLE001
            print(f"onion: handling received files failed: {e}", flush=True)
    return out


# ---------------------------------------------------------------- the web server Tor passes visitors to
if hasattr(socketserver, "UnixStreamServer"):
    class _UnixHTTP(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
else:   # (Windows: only a TCP port, for testing)
    _UnixHTTP = None


class _TCPHTTP(ThreadingHTTPServer):
    daemon_threads = True


_CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src data:; form-action 'self'; frame-ancestors 'none'; "
        "base-uri 'none'")
_STYLE = """<style>
body{font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;margin:0;background:#f6f7f9;color:#1d2330}
main{max-width:760px;margin:0 auto;padding:28px 18px}
h1{font-size:22px;margin:0 0 6px} p{margin:8px 0} .muted{color:#5b6475;font-size:14px}
table{width:100%;border-collapse:collapse;margin-top:16px;background:#fff;border:1px solid #dde1e8;border-radius:8px}
td,th{padding:10px 12px;border-bottom:1px solid #eceff3;text-align:left;vertical-align:top} th{font-size:13px;color:#5b6475}
td.s{white-space:nowrap;text-align:right;color:#5b6475} a{color:#1f5fbf;word-break:break-all}
form{background:#fff;border:1px solid #dde1e8;border-radius:8px;padding:16px;margin-top:16px}
textarea{width:100%;box-sizing:border-box;min-height:70px;margin-top:6px;font:inherit}
button{margin-top:12px;font:inherit;padding:8px 18px;border-radius:6px;border:0;background:#1f5fbf;color:#fff}
.ok{background:#e7f6ec;border:1px solid #b5e0c3;padding:12px;border-radius:8px}
.err{background:#fdecec;border:1px solid #f3b9b9;padding:12px;border-radius:8px}
</style>"""


def _page(title, body):
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width, initial-scale=1"><meta name="referrer" content="no-referrer">'
            f'<title>{html.escape(title)}</title>{_STYLE}</head><body><main>{body}</main></body></html>').encode()


class _Handler(BaseHTTPRequestHandler):
    server_version = "ZIMaker"
    sys_version = ""
    timeout = 300   # seconds a connection may stay silent (Tor can be slow, but not that slow)

    def log_message(self, *a):   # nothing about visitors is logged
        pass

    def _headers(self, code, ctype, length, extra=()):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Content-Security-Policy", _CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()

    def _html(self, b, code=200):
        self._headers(code, "text/html; charset=utf-8", len(b))
        if self.command != "HEAD":
            self.wfile.write(b)

    def _err(self, code, title, msg):
        self._html(_page(title, f"<h1>{html.escape(title)}</h1><p>{html.escape(msg)}</p>"), code)

    def _path(self):
        return urllib.parse.unquote(urllib.parse.urlsplit(self.path).path, errors="replace")


class _SendHandler(_Handler):
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        svc = self.server.svc
        path = self._path()
        files = list(svc.files)
        if path in ("/", "/index.html"):
            return self._html(self._index(files))
        if path == "/download" and len(files) == 1:
            return self._file(files[0])
        f = next((x for x in files if "/" + x["name"] == path), None)
        if not f:
            return self._err(404, "Not found", "That file isn't shared here.")
        return self._file(f)

    def _index(self, files):
        total = sum(f["size"] for f in files)
        rows = "".join(
            f'<tr><td><a href="/{urllib.parse.quote(f["name"])}" download>{html.escape(f["name"])}</a>'
            + (f'<div class="muted">{html.escape(f["title"])}</div>' if f.get("title") else "")
            + f'</td><td class="s">{hsize(f["size"])}</td></tr>' for f in files)
        listing = json.dumps([{"name": f["name"], "size": f["size"], "href": "/" + urllib.parse.quote(f["name"]),
                               "title": f.get("title", "")} for f in files]).replace("<", "\\u003c")
        body = (f"<h1>ZIM files shared with you</h1>"
                f'<p class="muted">{len(files)} file{"s" if len(files) != 1 else ""}, {hsize(total)} in all. '
                "Download each one with its link (a download that stops can be resumed). A ZIM file is a whole "
                "website or library in one file: open it with Kiwix (kiwix.org) or ZIMaker.</p>"
                f"<table><tr><th>File</th><th>Size</th></tr>{rows or '<tr><td>Nothing is shared at the moment.</td><td></td></tr>'}</table>"
                f'<script type="application/json" id="zimaker-files">{listing}</script>')
        return _page("ZIM files shared with you", body)

    def _file(self, f):
        svc = self.server.svc
        try:
            fh = open(f["path"], "rb")
            size = os.fstat(fh.fileno()).st_size
            mtime = os.fstat(fh.fileno()).st_mtime
        except OSError:
            return self._err(404, "Not found", "That file isn't there any more.")
        with fh:
            etag = f'"{size:x}-{int(mtime):x}"'
            start, end, code, resume = 0, size - 1, 200, False
            rng = self.headers.get("Range")
            if rng and (not self.headers.get("If-Range") or self.headers.get("If-Range") == etag):
                m = re.fullmatch(r"\s*bytes=(\d*)-(\d*)\s*", rng)
                if not m or (not m.group(1) and not m.group(2)):
                    return self._range_error(size)
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                    resume = not m.group(2)   # "the rest, from here": a download carrying on
                else:
                    start = max(0, size - int(m.group(2)))
                if start >= size or start > end:
                    return self._range_error(size)
                code = 206
            ascii_name = re.sub(r'[^A-Za-z0-9._ ()-]', "_", f["name"]) or "file"
            extra = [("Accept-Ranges", "bytes"), ("ETag", etag),
                     ("Content-Disposition", f"attachment; filename=\"{ascii_name}\"; "
                                             f"filename*=UTF-8''{urllib.parse.quote(f['name'])}")]
            if code == 206:
                extra.append(("Content-Range", f"bytes {start}-{end}/{size}"))
            self._headers(code, "application/octet-stream", end - start + 1, extra)
            if self.command == "HEAD":
                return
            tid = uuid.uuid4().hex[:8]
            svc.transfers[tid] = t = {"name": f["name"], "done": 0, "total": end - start + 1}
            try:
                fh.seek(start)
                left = end - start + 1
                while left > 0:
                    if svc.closed(self.server):
                        return
                    b = fh.read(min(CHUNK, left))
                    if not b:
                        return
                    self.wfile.write(b)
                    left -= len(b)
                    t["done"] += len(b)
                    svc.sent += len(b)
                if end == size - 1 and (start == 0 or resume):
                    svc.downloads += 1
            except OSError:
                pass   # the visitor went away
            finally:
                svc.transfers.pop(tid, None)

    def _range_error(self, size):
        self._headers(416, "text/plain", 0, [("Content-Range", f"bytes */{size}")])


class _BadUpload(Exception):
    pass


class _ReceiveHandler(_Handler):
    def do_GET(self):
        if self._path() not in ("/", "/index.html"):
            return self._err(404, "Not found", "There's nothing here.")
        self._html(self._form())

    do_HEAD = do_GET

    def _form(self, note=""):
        return _page("Send files", note + (
            "<h1>Send files</h1><p>Choose files to send. They go straight to the person who gave you this address, "
            "over Tor. Big files can take a long time: keep this page open until it says they've arrived.</p>"
            '<form method="post" action="/upload" enctype="multipart/form-data">'
            '<input type="file" name="file[]" multiple><p class="muted">You can also leave a message:</p>'
            '<textarea name="text" maxlength="100000"></textarea><button type="submit">Send</button></form>'))

    def do_POST(self):
        path = self._path()
        ajax = path == "/upload-ajax"   # what OnionShare's own upload page posts to (it answers in JSON)
        if path not in ("/upload", "/upload-ajax"):
            return self._err(404, "Not found", "There's nothing here.")
        svc = self.server.svc
        try:
            saved, message = self._receive(svc)
        except _BadUpload as e:
            if ajax:
                b = json.dumps({"error_flashes": [str(e)]}).encode()
                self._headers(400, "application/json", len(b))
                self.wfile.write(b)
                return
            return self._html(self._form(f'<p class="err">{html.escape(str(e))}</p>'), 400)
        n = len(saved)
        msg = (f"{n} file{'s' if n != 1 else ''} arrived" if n else "Nothing arrived") + \
              (" with your message" if message else "") + ". Thank you."
        if not n and not message:
            msg = "No files were chosen."
        if ajax:
            b = json.dumps({"info_flashes": [msg]}).encode()
            self._headers(200, "application/json", len(b))
            self.wfile.write(b)
        else:
            self._html(self._form(f'<p class="ok">{html.escape(msg)}</p>'))
        if n or message:
            rec = {"t": time.time(), "files": [{"name": os.path.basename(p), "size": os.path.getsize(p), "path": p}
                                               for p in saved],
                   "message": message[:2000], "jobs": []}
            svc.uploads.insert(0, rec)
            del svc.uploads[50:]
            if saved:
                rec["jobs"] = _notify(saved, "upload", svc.convert)

    def _receive(self, svc):
        """Read one upload (multipart/form-data) straight to disk. Returns (saved paths, message)."""
        ctype = self.headers.get("Content-Type", "")
        m = re.search(r'boundary="?([^";]{1,70})"?', ctype)
        if not ctype.lower().startswith("multipart/form-data") or not m:
            raise _BadUpload("That wasn't a file upload.")
        if self.headers.get("Transfer-Encoding") or not (self.headers.get("Content-Length") or "").isdigit():
            raise _BadUpload("Your browser didn't say how big the upload is.")
        length = int(self.headers["Content-Length"])
        folder = svc.folder
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError:
            raise _BadUpload("The files can't be saved at the moment.") from None
        if _free(folder) < length + KEEP_FREE:
            raise _BadUpload("There isn't enough space here for that upload at the moment.")
        stamp = time.strftime("%Y-%m-%d"), time.strftime("%H%M%S-") + uuid.uuid4().hex[:4]
        sink = _UploadSink(os.path.join(folder, *stamp), folder, svc, self.server)
        tid = uuid.uuid4().hex[:8]
        svc.transfers[tid] = sink.progress
        sink.progress["total"] = length
        try:
            _multipart(self.rfile, length, m.group(1).encode("latin-1", "replace"), sink)
        except _BadUpload:
            sink.discard()
            raise
        except (OSError, ValueError) as e:
            sink.discard()
            raise _BadUpload(f"The upload didn't finish ({getattr(e, 'strerror', None) or e}).") from None
        finally:
            svc.transfers.pop(tid, None)
        return sink.saved, sink.message


class _UploadSink:
    """Where the parts of one upload go: files into their own folder (<folder>/<date>/<time>/), the message kept."""

    def __init__(self, where, folder, svc, server):
        self.where, self.folder, self.svc, self.server = where, folder, svc, server
        self.saved, self.message, self.parts = [], "", 0
        self.cur = None
        self.progress = {"name": "upload", "done": 0, "total": 0, "upload": True}

    def start(self, headers):
        self.parts += 1
        if self.parts > 1000:
            raise _BadUpload("Too many files in one upload (at most 1000).")
        h = headers.decode("utf-8", "replace")
        cd = next((ln.split(":", 1)[1] for ln in h.split("\r\n") if ln.lower().startswith("content-disposition:")), "")
        name = re.search(r'(?:^|;)\s*name="([^"]*)"', cd)
        fn = re.search(r'(?:^|;)\s*filename="([^"]*)"', cd) or re.search(r'(?:^|;)\s*filename=([^;]+)', cd)
        if fn is not None:
            if not fn.group(1).strip():
                return _Discard()   # a file field with no file chosen
            os.makedirs(self.where, exist_ok=True)
            final = unique_path(self.where, safe_name(urllib.parse.unquote(fn.group(1).strip()), "upload"))
            self.progress["name"] = os.path.basename(final)
            self.cur = _PartFile(final, self)
            return self.cur
        if name and name.group(1) == "text":
            return _Text(self)
        return _Discard()

    def discard(self):
        """A failed upload leaves nothing behind (the sender sees it failed, and will likely try again)."""
        if self.cur:
            self.cur.abort()
        for p in self.saved + [os.path.join(self.where, "message.txt")]:
            try:
                os.remove(p)
            except OSError:
                pass
        self.saved = []
        for d in (self.where, os.path.dirname(self.where)):
            try:
                os.rmdir(d)   # only if empty
            except OSError:
                pass


class _Discard:
    def write(self, b):
        pass

    def close(self):
        pass


class _Text:
    def __init__(self, sink):
        self.sink, self.b = sink, b""

    def write(self, b):
        if len(self.b) < 512 * 1024:
            self.b += b[:512 * 1024 - len(self.b)]

    def close(self):
        self.sink.message = self.b.decode("utf-8", "replace").strip()
        if self.sink.message:
            os.makedirs(self.sink.where, exist_ok=True)
            with open(os.path.join(self.sink.where, "message.txt"), "w", encoding="utf-8") as f:
                f.write(self.sink.message + "\n")


class _PartFile:
    def __init__(self, final, sink):
        self.final, self.sink, self.part = final, sink, final + ".zimaker-part"
        self.f = open(self.part, "wb")
        self.n = 0

    def write(self, b):
        if self.sink.svc.closed(self.sink.server):
            raise _BadUpload("Receiving was turned off.")
        self.f.write(b)
        self.n += len(b)
        self.sink.progress["done"] += len(b)
        if self.n % (64 << 20) < len(b) and _free(self.sink.folder) < KEEP_FREE:
            raise _BadUpload("There isn't enough space here for that upload at the moment.")

    def close(self):
        self.f.close()
        os.replace(self.part, self.final)
        self.sink.saved.append(self.final)
        self.sink.cur = None

    def abort(self):
        try:
            self.f.close()
            os.remove(self.part)
        except OSError:
            pass


def _multipart(rfile, length, boundary, sink):
    """Stream a multipart/form-data body of `length` bytes: sink.start(raw headers) gives each part's writer."""
    delim = b"\r\n--" + boundary
    keep = len(delim) - 1
    buf, left = b"\r\n", length   # the leading CRLF makes the first boundary look like all the others

    def more():
        nonlocal buf, left
        if left <= 0:
            raise _BadUpload("The upload was cut off.")
        b = rfile.read(min(CHUNK, left))
        if not b:
            raise _BadUpload("The upload was cut off.")
        left -= len(b)
        buf += b

    while True:   # anything before the first boundary is ignored
        i = buf.find(delim)
        if i >= 0:
            buf = buf[i + len(delim):]
            break
        buf = buf[-keep:]
        more()
    while True:
        while len(buf) < 2:
            more()
        if buf.startswith(b"--"):
            return   # the closing boundary
        j = buf.find(b"\r\n")
        while j < 0:
            if len(buf) > 1024:
                raise _BadUpload("That upload isn't laid out the usual way.")
            more()
            j = buf.find(b"\r\n")
        buf = buf[j + 2:]
        if buf.startswith(b"\r\n"):
            headers, buf = b"", buf[2:]
        else:
            k = buf.find(b"\r\n\r\n")
            while k < 0:
                if len(buf) > 16384:
                    raise _BadUpload("That upload isn't laid out the usual way.")
                more()
                k = buf.find(b"\r\n\r\n")
            headers, buf = buf[:k], buf[k + 4:]
        part = sink.start(headers)
        while True:
            i = buf.find(delim)
            if i >= 0:
                part.write(buf[:i])
                buf = buf[i + len(delim):]
                part.close()
                break
            if len(buf) > keep:
                part.write(buf[:-keep])
                buf = buf[-keep:]
            more()


# ---------------------------------------------------------------- onion services (send, receive)
class Service:
    def __init__(self, kind):
        self.kind = kind
        self.lock = threading.RLock()
        self.gen = 0
        self.state, self.message = "off", ""   # off | starting | publishing | on | error
        self.address = self.key = ""
        self.public = False
        self.want = None            # (public, persistent) it was started with
        self.failed_at, self.retries = 0, 0
        self.ctl = self.httpd = None
        self.files = []             # send: [{"name", "path", "size", "title"}]
        self.folder, self.convert = "", True   # receive
        self.transfers = {}         # in progress: id -> {"name", "done", "total"}
        self.uploads = []           # receive: the latest uploads, newest first
        self.sent = self.downloads = 0

    def closed(self, server):
        """Has the web server a request runs in been stopped (turned off, or restarted)?"""
        return server is not self.httpd

    def configure(self, on, public=False, persistent=True, files=None, folder="", convert=True):
        with self.lock:
            if files is not None:
                self.files = files
            self.folder, self.convert = folder, convert
            if not on:
                self.want = None
                self.retries = 0
                if self.state != "off":
                    self._stop()
                return
            want = (bool(public), bool(persistent))
            if self.state == "error" and self.want == want:
                return   # keep_alive() tries again, a few times
            if self.want != want or self.state == "off":
                self.retries = 0
                self._restart(want)

    def keep_alive(self):
        with self.lock:
            if self.want and self.state == "error" and self.retries < 3 and time.time() - self.failed_at > 60:
                self.retries += 1
                self._restart(self.want)

    def new_address(self):
        with self.lock:
            forget_address(self.kind)
            if self.want:
                self._restart(self.want)

    def _restart(self, want):
        self._teardown("off")   # (Tor keeps running: it's needed again at once)
        self.want = want
        self.gen += 1
        self.state, self.message = "starting", "Starting Tor…"
        threading.Thread(target=self._run, args=(self.gen, *want), daemon=True).start()

    def _teardown(self, state, message=""):
        """Take the address down and stop the web server (the caller holds the lock)."""
        self.gen += 1
        ctl, httpd = self.ctl, self.httpd
        self.ctl = self.httpd = None
        self.state, self.message, self.address, self.key = state, message, "", ""
        _close(ctl, httpd)

    def _stop(self):
        self._teardown("off")
        tor.release(self.kind)

    def _fail(self, gen, msg):
        with self.lock:
            if gen == self.gen:
                self._teardown("error", msg)
                self.failed_at = time.time()

    def _serve(self):
        """Start this service's own web server, reachable only by Tor: a Unix socket in a folder only this account
        can open (a TCP port on 127.0.0.1 where there are none). Returns (server, Tor's target for it)."""
        handler = _SendHandler if self.kind == "send" else _ReceiveHandler
        sock = os.path.join(tor.private_dir(DIR), f"{self.kind}.sock")
        if _UnixHTTP and os.name != "nt" and len(sock) < 100 and re.fullmatch(r"[^\s,\"\\]+", sock):
            try:
                os.remove(sock)
            except OSError:
                pass
            httpd = _UnixHTTP(sock, handler)
            target = "unix:" + sock
        else:
            httpd = _TCPHTTP(("127.0.0.1", 0), handler)
            target = f"127.0.0.1:{httpd.server_address[1]}"
        httpd.svc = self
        threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True).start()
        return httpd, target

    def _run(self, gen, public, persistent):
        ctl = httpd = None
        handed = False   # once ctl and httpd are the service's, _teardown closes them
        try:
            tor.start(self.kind)
            with self.lock:
                if gen == self.gen:
                    self.message = "Connecting to the Tor network…"
            tor.wait_ready(cancelled=lambda: gen != self.gen)
            httpd, target = self._serve()
            keys = _load_keys(self.kind, persistent)
            if not public and not (keys.get("auth_priv") and keys.get("auth_pub")):
                keys["auth_priv"], keys["auth_pub"] = new_client_keys()
            ctl = tor.Controller()
            ctl.command("SETEVENTS HS_DESC")
            cmd = "ADD_ONION " + (keys.get("service") or "NEW:ED25519-V3")
            cmd += (" Flags=V3Auth" if not public else "") + f" Port=80,{target}"
            cmd += (f" ClientAuthV3={keys['auth_pub']}" if not public else "")
            for attempt in range(20):
                with self.lock:   # (changed meanwhile: the newer start adds the address, not this one)
                    if gen != self.gen:
                        raise _Superseded()
                try:
                    reply = ctl.command(cmd)
                    break
                except RuntimeError as e:
                    # the same (kept) address just taken down: Tor lets go of it a moment after its connection
                    # closes, and refuses it until then
                    if "collision" not in str(e).lower() or attempt == 19:
                        raise
                    time.sleep(0.5)
            sid = next((ln.split("=", 1)[1] for ln in reply if ln.startswith("ServiceID=")), "")
            pk = next((ln.split("=", 1)[1] for ln in reply if ln.startswith("PrivateKey=")), "")
            if not re.fullmatch(r"[a-z2-7]{56}", sid):
                raise RuntimeError("Tor didn't give an onion address.")
            if pk:
                keys["service"] = pk
            if persistent:
                _save_keys(self.kind, keys)
            with self.lock:
                if gen != self.gen:
                    raise _Superseded()
                self.ctl, self.httpd = ctl, httpd
                handed = True
                self.address, self.key, self.public = f"http://{sid}.onion", "" if public else keys["auth_priv"], public
                self.state, self.message = "publishing", "Publishing the address in the Tor network…"
                self.retries = 0
            # Tor announces the address to a few of its directories; once one has it, visitors can find it
            t = threading.Timer(150, self._published_anyway, args=(gen,))
            t.daemon = True
            t.start()
            ctl.sock.settimeout(None)
            dirs = set()
            while gen == self.gen:
                parts = ctl.read_event().split()
                if len(parts) >= 6 and parts[1] == "HS_DESC":
                    if parts[2] == "UPLOAD" and parts[3] == sid:
                        dirs.add(parts[5])
                    elif parts[2] == "UPLOADED" and parts[5] in dirs:
                        with self.lock:
                            if gen == self.gen and self.state == "publishing":
                                self.state, self.message = "on", ""
        except Exception as e:  # noqa: BLE001  (also when it was turned off: its connection to Tor is closed)
            if not handed:
                _close(ctl, httpd)
            if gen == self.gen and not isinstance(e, _Superseded):
                if handed or "closed the control connection" in str(e):   # Tor went away while in use
                    msg = "Tor stopped unexpectedly (its log is onion/tor.log in ZIMaker's data folder)."
                elif isinstance(e, RuntimeError):
                    msg = str(e)
                elif isinstance(e, OSError):
                    msg = f"ZIMaker couldn't use Tor ({e.strerror or e})."
                else:
                    msg = f"{type(e).__name__}: {e}"
                self._fail(gen, msg)

    def _published_anyway(self, gen):
        with self.lock:
            if gen == self.gen and self.state == "publishing":
                self.state, self.message = "on", ""

    def info(self):
        with self.lock:
            out = {"state": self.state, "message": self.message, "address": self.address, "key": self.key,
                   "public": self.public, "persistent": bool(self.want and self.want[1]),
                   "saved_address": os.path.exists(_keys_path(self.kind)),
                   "transfers": [dict(t) for t in self.transfers.values()]}
            if self.kind == "send":
                out.update(files=[{"name": f["name"], "path": f["path"], "size": f["size"], "title": f.get("title", "")}
                                  for f in self.files], sent=self.sent, downloads=self.downloads)
            else:
                out.update(folder=self.folder, convert=self.convert,
                           uploads=[dict(u, files=[dict(f) for f in u["files"]]) for u in self.uploads])
            return out


class _Superseded(Exception):
    pass


def _close(ctl, httpd):
    if ctl:
        ctl.close()    # Tor takes an address down with the control connection that made it

    def down():
        httpd.shutdown()
        httpd.server_close()
        if _UnixHTTP and isinstance(httpd, _UnixHTTP):
            try:
                os.remove(httpd.server_address)
            except (OSError, TypeError):
                pass
    if httpd:
        threading.Thread(target=down, daemon=True).start()


SERVICES = {"send": Service("send"), "receive": Service("receive")}


def send_files(paths_titles):
    """The files to send, from (path, title) pairs: regular files only, each under a name used once."""
    out, names = [], set()
    for path, title in paths_titles:
        try:
            rp = os.path.realpath(path)
            st = os.stat(rp)
        except OSError:
            continue
        if not os.path.isfile(rp):
            continue
        name = safe_name(os.path.basename(path), "file.zim")
        stem, ext = os.path.splitext(name)
        i = 2
        while name.lower() in names:
            name = f"{stem} ({i}){ext}"
            i += 1
        names.add(name.lower())
        out.append({"name": name, "path": rp, "size": st.st_size, "title": title or ""})
    return out


# ---------------------------------------------------------------- downloading from an OnionShare address
SOCKS_ERRORS = {
    "240": "Tor couldn't find that onion address. The share may have stopped (OnionShare stops when its window is "
           "closed, and by default after the first download), or the address may be mistyped.",
    "241": "That onion address's information in the Tor network is damaged; ask for the address again.",
    "242": "Tor found the address but couldn't connect to it (it may have just stopped). Try again in a minute.",
    "243": "Tor couldn't connect to the address (it may have just stopped). Try again in a minute.",
    "244": "That address is private: paste its private key too (52 letters and digits, from whoever sent it).",
    "245": "That private key isn't the right one for this address.",
    "246": "That isn't a valid onion address.",
    "247": "The address didn't answer in time. Try again in a minute.",
}


def parse_address(text):
    """The 56-letter onion name in an address someone pasted (http://….onion/…, or just ….onion)."""
    m = re.search(r"\b([a-z2-7]{56})\.onion\b", (text or "").strip().lower())
    if not m:
        raise RuntimeError("That isn't an onion address: it looks like http://… .onion, with 56 letters and digits "
                           "before .onion.")
    return m.group(1)


class _ListPage(HTMLParser):
    """What a share's page lists: ZIMaker's own list, or the rows of an OnionShare share page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta, self.zimaker, self.upload_form = {}, None, False
        self.rows, self.dirs = [], []
        self._in_json = False
        self._json = ""
        self._divs = []        # open <div>s: (classes, is the file list, row record or None)
        self._row = None
        self._text_to = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta" and a.get("name"):
            self.meta[a["name"].lower()] = a.get("content") or ""
        elif tag == "script" and a.get("id") == "zimaker-files":
            self._in_json = True
        elif tag == "input" and (a.get("type") or "").lower() == "file":
            self.upload_form = True
        elif tag == "div":
            # OnionShare's list: <div id="file-list"> holds one <div class="d-flex ..."> per entry; a file's has the
            # class "row" too (so has the header, which has no link), a folder's doesn't
            cls = (a.get("class") or "").split()
            is_list = a.get("id") == "file-list"
            row = None
            if not is_list and self._row is None and "d-flex" in cls and any(d[1] for d in self._divs):
                row = self._row = {"file": "row" in cls, "href": None, "name": "", "size": ""}
            self._divs.append((cls, is_list, row))
            if self._row is not None and "size" in cls:
                self._text_to = "size"
        elif tag == "a" and self._row is not None and a.get("href"):
            self._row["href"] = a["href"]
        elif tag == "span" and self._row is not None and "cell-data" in (a.get("class") or "").split():
            self._text_to = "name"

    def handle_endtag(self, tag):
        if tag == "script":
            self._in_json = False
        elif tag == "div" and self._divs:
            cls, _, row = self._divs.pop()
            if row is not None:
                if row["href"]:
                    (self.rows if row["file"] else self.dirs).append(row)
                self._row = None
            self._text_to = None
        elif tag == "span":
            self._text_to = None

    def handle_data(self, data):
        if self._in_json:
            self._json += data
        elif self._row is not None and self._text_to:
            self._row[self._text_to] = (self._row[self._text_to] + data).strip()

    def close(self):
        super().close()
        if self._json:
            try:
                v = json.loads(self._json)
                self.zimaker = v if isinstance(v, list) else None
            except ValueError:
                self.zimaker = None


class Fetch:
    def __init__(self, onion, key, folder):
        self.id = uuid.uuid4().hex[:12]
        self.onion, self.key, self.folder = onion, key, folder
        self.state, self.message = "starting", "Starting Tor…"   # starting | listing | downloading | done | error
        self.items = []          # {"name", "rel", "href", "size", "done", "state", "path", "zim"}
        self.started = time.time()
        self.cancelled = False
        self.stopped_why = ""    # why it was cancelled, when it wasn't the Cancel button
        self.rate, self._last = 0, (time.time(), 0)
        self.zip_note = ""

    # -- HTTP through Tor
    def _conn(self):
        if tor.S["state"] != "on":
            raise RuntimeError("Tor stopped.")
        p = C.clean_proxy({"type": "socks5", "host": "127.0.0.1", "port": tor.S["socks"]})
        return C._SocksHTTP(f"{self.onion}.onion", 80, proxy=p, timeout=180)

    def _get(self, path, headers=None):
        c = self._conn()
        try:
            c.request("GET", path, headers={"User-Agent": C.UA["User-Agent"], "Accept-Encoding": "identity",
                                            **(headers or {})})
            return c, c.getresponse()
        except BaseException:
            c.close()
            raise

    def _page(self, path):
        last = None
        for attempt in range(3):   # the first visit to an onion address often takes a couple of tries
            if self.cancelled:
                raise RuntimeError("Cancelled.")
            try:
                c, r = self._get(path)
                try:
                    if r.status != 200:
                        raise RuntimeError(f"The share answered {r.status} {r.reason}.")
                    return r.read(4 << 20).decode("utf-8", "replace")
                finally:
                    c.close()
            except OSError as e:
                last = e
                code = re.search(r"SOCKS error (\d+)", str(e))
                if code and code.group(1) in ("244", "245", "246"):
                    break
                time.sleep(5 + attempt * 5)
        raise RuntimeError(_why(last))

    # -- the steps
    def run(self):
        user = "fetch-" + self.id
        try:
            tor.start(user)
            self.message = "Connecting to the Tor network…"
            tor.wait_ready(cancelled=lambda: self.cancelled)
            if self.key:
                tor.add_client_key(self.onion, self.key)
            self.state, self.message = "listing", "Opening the address…"
            self._list("/", "", 0, [0])
            if not self.items:
                raise RuntimeError("Nothing is shared at that address at the moment.")
            os.makedirs(self.folder, exist_ok=True)
            self.state, self.message = "downloading", ""
            for it in list(self.items):   # (a zip's files are added to the list as they come out)
                if self.cancelled:
                    raise RuntimeError("Cancelled.")
                self._download(it)
            failed = [it for it in self.items if it["state"] not in ("done", "unzipped")]
            self.state = "done"
            self.message = f"{len(failed)} of {len(self.items)} files couldn't be downloaded." if failed else ""
        except Exception as e:  # noqa: BLE001
            self.state = "error"
            self.message = (self.stopped_why or "Cancelled.") if self.cancelled else \
                (str(e) if isinstance(e, RuntimeError) else _why(e))
        finally:
            tor.release(user)

    def _list(self, path, rel, depth, pages):
        pages[0] += 1
        if pages[0] > 300 or depth > 8:
            return
        text = self._page(path)
        p = _ListPage()
        p.feed(text)
        p.close()
        if p.zimaker is not None:   # another ZIMaker's share
            for x in p.zimaker[:2000]:
                if isinstance(x, dict) and isinstance(x.get("href"), str) and x["href"].startswith("/"):
                    self._add(x["href"], safe_name(x.get("name"), "file.zim"), rel, _int(x.get("size")))
            return
        if "onionshare-filename" in p.meta or p.rows or p.dirs:
            # (OnionShare on Windows writes links inside folders with "\": a browser reads that as "/", so do that too)
            for r in p.rows:
                href = urllib.parse.urljoin(path, r["href"].replace("\\", "/"))
                if href != "/download":
                    self._add(href, safe_name(r["name"] or urllib.parse.unquote(href.rsplit("/", 1)[-1])), rel, 0)
            for d in p.dirs:   # (OnionShare's folder links have no "/" at the end, and need none)
                href = urllib.parse.urljoin(path, d["href"].replace("\\", "/"))
                if href.startswith("/") and href.rstrip("/") != path.rstrip("/"):
                    try:
                        self._list(href, os.path.join(rel, safe_name(d["name"], "folder")), depth + 1, pages)
                    except RuntimeError:
                        if self.cancelled:
                            raise
            if path == "/" and not self.items:
                # no links to single files: only "Download Files" (OnionShare's default: the file itself, or a zip
                # of all of them; the share stops after it has been downloaded once)
                name = safe_name(p.meta.get("onionshare-filename") or "download", "download")
                self._add("/download", name, "", _int(p.meta.get("onionshare-filesize")))
            return
        if p.upload_form:
            raise RuntimeError("That address is for sending files to (an OnionShare upload address), not for "
                               "downloading from.")
        if path == "/":
            raise RuntimeError("There's no list of shared files at that address. It may be an OnionShare website "
                               "or chat, or the share was already downloaded (OnionShare stops sharing after the "
                               "first download unless told not to).")

    def _add(self, href, name, rel, size):
        if len(self.items) >= 2000 or any(it["href"] == href for it in self.items):
            return
        self.items.append({"href": href, "name": name, "rel": rel, "size": size, "done": 0, "state": "waiting",
                           "path": "", "zim": False, "error": ""})

    def _download(self, it):
        folder = os.path.join(self.folder, it["rel"]) if it["rel"] else self.folder
        os.makedirs(folder, exist_ok=True)
        if it["size"] and _free(folder) < it["size"] + KEEP_FREE:
            it.update(state="error", error=f"Not enough free space for it ({hsize(it['size'])}).")
            return
        part = os.path.join(folder, it["name"] + ".zimaker-part")
        have = os.path.join(folder, it["name"])
        if it["size"] and not os.path.exists(part) and os.path.isfile(have) and os.path.getsize(have) == it["size"]:
            # downloaded completely last time (this is the same address downloaded again): not again
            it.update(state="done", path=have, done=it["size"], zim=is_zim(have))
            if it["zim"]:
                _notify([have], "fetch", False)   # (in Your ZIM files already, unless removed from there since)
            return
        it["state"] = "downloading"
        tries = 0
        while True:
            if self.cancelled:
                raise RuntimeError("Cancelled.")
            have = os.path.getsize(part) if os.path.exists(part) else 0
            try:
                c, r = self._get(urllib.parse.quote(it["href"], safe="/%"),
                                 {"Range": f"bytes={have}-"} if have else None)
            except OSError as e:
                tries += 1
                if tries > 5:
                    it.update(state="error", error=_why(e))
                    return
                time.sleep(min(60, 5 * tries))
                continue
            try:
                if r.status == 416 and have and (not it["size"] or have == it["size"]):
                    break   # it was all here already
                if r.status not in (200, 206):
                    it.update(state="error", error=f"The share answered {r.status} {r.reason}.")
                    return
                if r.status == 206:
                    m = re.match(r"bytes (\d+)-\d+/(\d+|\*)", r.getheader("Content-Range") or "")
                    if not m or int(m.group(1)) != have:
                        os.remove(part)
                        continue
                    if m.group(2) != "*":
                        it["size"] = int(m.group(2))
                else:
                    have = 0
                    n = r.getheader("Content-Length")
                    if n and n.isdigit():
                        it["size"] = int(n)
                    if it["href"] == "/download":   # OnionShare's single download: its real name
                        cd = r.getheader("Content-Disposition") or ""
                        m = re.search(r"filename\*=UTF-8''([^;]+)", cd) or re.search(r'filename="([^"]+)"', cd)
                        if m:
                            it["name"] = safe_name(urllib.parse.unquote(m.group(1)), it["name"])
                it["done"] = have
                with open(part, "ab" if have else "wb") as f:
                    while True:
                        if self.cancelled:
                            raise RuntimeError("Cancelled.")
                        b = r.read(CHUNK)
                        if not b:
                            break
                        f.write(b)
                        it["done"] += len(b)
                        self._rate(len(b))
                        if it["done"] % (64 << 20) < len(b) and _free(folder) < KEEP_FREE:
                            it.update(state="error", error="The disk is nearly full.")
                            return
                if it["size"] and it["done"] < it["size"]:
                    raise OSError("the download was cut off")
                break
            except (OSError, ValueError) as e:   # (http.client's errors are OSErrors or ValueErrors)
                tries += 1
                if tries > 5:
                    it.update(state="error", error=_why(e))
                    return
                time.sleep(min(60, 5 * tries))
            finally:
                c.close()
        dest = unique_path(folder, it["name"])
        os.replace(part, dest)
        it.update(state="done", path=dest, done=os.path.getsize(dest), size=os.path.getsize(dest))
        it["zim"] = is_zim(dest)
        if not it["zim"] and it["href"] == "/download" and dest.lower().endswith(".zip"):
            self._unzip(it, dest)
            return
        if it["zim"]:
            _notify([dest], "fetch", False)

    def _unzip(self, it, path):
        """OnionShare sends several files as one zip: take them out (safely), then drop the zip."""
        try:
            with zipfile.ZipFile(path) as z:
                members = [m for m in z.infolist() if not m.is_dir()][:10000]
                total = sum(m.file_size for m in members)
                if _free(os.path.dirname(path)) < total + KEEP_FREE:
                    self.zip_note = "Not enough free space to take the files out of the zip."
                    return
                out = os.path.dirname(path)   # (the download's own new folder already: no folder for the zip too)
                zims = []
                for m in members:
                    parts = [safe_name(x, "file") for x in m.filename.replace("\\", "/").split("/") if x not in ("", ".", "..")]
                    if not parts:
                        continue
                    d = os.path.join(out, *parts[:-1])
                    os.makedirs(d, exist_ok=True)
                    dest = os.path.join(d, parts[-1])
                    if not (os.path.isfile(dest) and os.path.getsize(dest) == m.file_size):  # (else: same share again)
                        dest = unique_path(d, parts[-1])
                        with z.open(m) as src, open(dest, "wb") as dst:
                            shutil.copyfileobj(src, dst, CHUNK)
                    item = {"href": "", "name": os.path.relpath(dest, self.folder).replace(os.sep, "/"), "rel": "",
                            "size": m.file_size, "done": m.file_size, "state": "done", "path": dest,
                            "zim": is_zim(dest), "error": ""}
                    self.items.append(item)
                    if item["zim"]:
                        zims.append(dest)
            os.remove(path)
            it.update(state="unzipped", path="")
            if zims:
                _notify(zims, "fetch", False)
        except (OSError, zipfile.BadZipFile, ValueError) as e:
            self.zip_note = f"The zip couldn't be opened ({e})."

    def _rate(self, n):
        t0, b0 = self._last
        now = time.time()
        b0 += n
        if now - t0 >= 2:
            self.rate = int(b0 / (now - t0))
            self._last = (now, 0)
        else:
            self._last = (t0, b0)

    def info(self):
        items = [dict(it) for it in self.items]
        return {"id": self.id, "address": f"http://{self.onion}.onion", "private": bool(self.key),
                "folder": self.folder, "state": self.state, "message": self.message, "zip_note": self.zip_note,
                "rate": self.rate if self.state == "downloading" else 0, "started": self.started,
                "items": items, "others": [it["path"] for it in items if it["state"] == "done" and not it["zim"]]}


def _int(v):
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return 0


def _why(e):
    s = str(e or "")
    m = re.search(r"SOCKS error (\d+)", s)
    if m and m.group(1) in SOCKS_ERRORS:
        return SOCKS_ERRORS[m.group(1)]
    if "host unreachable" in s or "timed out" in s.lower():
        return ("Tor couldn't reach that address. The share may have stopped, the address may be mistyped, or a "
                "private key may be needed.")
    return f"The download failed ({s or type(e).__name__})."


FETCHES = {}


def fetch(address, key, folder):
    onion = parse_address(address)
    key = re.sub(r"\s+", "", key or "").upper()
    if key and not re.fullmatch(r"[A-Z2-7]{52}", key):
        raise RuntimeError("That private key doesn't look right: it's 52 letters and digits (A–Z and 2–7).")
    if any(f.onion == onion and f.state in ("starting", "listing", "downloading") for f in FETCHES.values()):
        raise RuntimeError("That address is already being downloaded.")
    f = Fetch(onion, key, os.path.join(folder, f"OnionShare {onion[:8]}"))
    FETCHES[f.id] = f
    for old in sorted(FETCHES.values(), key=lambda x: x.started)[:-20]:
        if old.state in ("done", "error"):
            FETCHES.pop(old.id, None)
    threading.Thread(target=f.run, daemon=True).start()
    return f


# ---------------------------------------------------------------- for the server
def apply(send, receive):
    """Start, change or stop the two services: send = dict(on, public, persistent, files), receive = dict(on,
    public, persistent, folder, convert)."""
    SERVICES["send"].configure(**send)
    SERVICES["receive"].configure(**receive)


def keep_alive():
    for s in SERVICES.values():
        s.keep_alive()


def proxy_changed():
    """After Settings change: if Tor is running with a different proxy than the one now set, start it again with the
    new one, since with a proxy set nothing may keep connecting some other way. Sending and receiving come back (on
    the same addresses, if kept); a download stops and carries on when started again."""
    if not tor.proxy_changed():
        return
    wants = {}
    for s in SERVICES.values():
        with s.lock:
            wants[s.kind] = s.want
            if s.state != "off":
                s._teardown("off")
    for f in FETCHES.values():
        if f.state in ("starting", "listing", "downloading"):
            f.stopped_why = "Stopped because the proxy in ⚙ Settings changed: download it again to carry on."
            f.cancelled = True
    tor.stop_all()
    for s in SERVICES.values():
        with s.lock:
            if wants[s.kind]:
                s.retries = 0
                s._restart(wants[s.kind])


def running():
    """A service is on (or will try again): ZIMaker keeps running in the background for it, if allowed."""
    return any(s.want for s in SERVICES.values())


def busy():
    """Something is being transferred: a download from an onion address, or someone's upload or download."""
    return any(f.state in ("starting", "listing", "downloading") for f in FETCHES.values()) or \
        any(s.transfers for s in SERVICES.values())


def status():
    return {"tor": {"installed": tor.installed(), "state": tor.S["state"], "progress": tor.S["progress"],
                    "message": tor.S["message"]},
            "send": SERVICES["send"].info(), "receive": SERVICES["receive"].info(),
            "fetches": [f.info() for f in sorted(FETCHES.values(), key=lambda x: -x.started)]}


def stop_all():
    for s in SERVICES.values():
        with s.lock:
            s.want = None
            if s.state != "off":
                s._stop()
    for f in FETCHES.values():
        f.cancelled = True
    tor.stop_all()
