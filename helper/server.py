#!/usr/bin/env python3
"""iPhone Storage Manager: local helper.

Runs on your laptop, talks to the iPhone over USB, and serves a small JSON API plus the web UI
on http://127.0.0.1:8765. The hosted UI (Vercel) calls this same API from your browser.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import io
import json
import mimetypes
import os
import posixpath
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backends import DeviceError, MockBackend, RealBackend, is_deletable, valid_device_path  # noqa: E402

VERSION = "1.0.0"
HOME = Path.home()
CONF_DIR = HOME / ".iphone-storage-manager"
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
DEFAULT_UI_URL = "https://iphone-storage-manager.vercel.app"
THUMB_LIMIT = 40 * 1024 * 1024
MEDIA_TYPES = {
    ".mov": "video/quicktime", ".mp4": "video/mp4", ".m4v": "video/mp4", ".3gp": "video/3gpp", ".avi": "video/x-msvideo",
    ".m4a": "audio/mp4", ".mp3": "audio/mpeg", ".aac": "audio/aac", ".wav": "audio/wav", ".caf": "audio/x-caf", ".amr": "audio/amr",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp",
}
VIDEO_EXT = (".mov", ".mp4", ".m4v", ".3gp", ".avi")


def find_ffmpeg() -> str | None:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:  # bundled binary from the optional imageio-ffmpeg package
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return None


FFMPEG = find_ffmpeg()

try:  # optional: nicer thumbnails, HEIC support
    from PIL import Image, ImageOps

    try:
        from pillow_heif import register_heif_opener

        register_heif_opener()
    except Exception:  # noqa: BLE001
        pass
except Exception:  # noqa: BLE001
    Image = None


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------
class Job:
    def __init__(self, kind: str, **meta):
        self.id = uuid.uuid4().hex[:10]
        self.kind = kind
        self.state = "running"  # running | done | cancelled | error
        self.message = ""
        self.files_total = 0
        self.files_done = 0
        self.bytes_total = 0
        self.bytes_done = 0
        self.current = ""
        self.items: list[dict] = []
        self.started = time.time()
        self.finished = None
        self.cancel = threading.Event()
        self.meta = meta
        self.free_before = None
        self.free_after = None
        self.freed_bytes = 0
        self.result = None

    def public(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "state": self.state,
            "message": self.message,
            "filesTotal": self.files_total,
            "filesDone": self.files_done,
            "bytesTotal": self.bytes_total,
            "bytesDone": self.bytes_done,
            "current": self.current,
            "items": self.items[-400:],
            "counts": {
                s: sum(1 for i in self.items if i["status"] == s) for s in ("moved", "copied", "deleted", "skipped", "failed")
            },
            "elapsed": (self.finished or time.time()) - self.started,
            "dest": self.meta.get("dest"),
            "freeBefore": self.free_before,
            "freeAfter": self.free_after,
            "freedBytes": self.freed_bytes,
            "result": self.result,
        }


class App:
    def __init__(self, backend, token: str, port: int, extra_origins: list[str]):
        self.backend = backend
        self.token = token
        self.port = port
        self.extra_origins = extra_origins
        self.jobs: dict[str, Job] = {}
        self.library: dict | None = None
        self.lock = threading.Lock()
        self.thumb_dir = CONF_DIR / ("thumbs-mock" if backend.name == "mock" else "thumbs")
        self.thumb_dir.mkdir(parents=True, exist_ok=True)

    def busy(self) -> bool:
        return any(j.state == "running" and j.kind in ("transfer", "delete", "selftest") for j in self.jobs.values())


# ---------------------------------------------------------------------------
# Job workers
# ---------------------------------------------------------------------------
def safe_local_path(dest: Path, device_path: str) -> Path:
    rel = device_path.lstrip("/")
    target = (dest / rel).resolve()
    if dest.resolve() not in target.parents:
        raise ValueError("path escapes destination")
    return target


def sha1_file(p: Path) -> bytes:
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.digest()


def free_now(app: App):
    try:
        return int(app.backend.info()["free"])
    except Exception:  # noqa: BLE001
        return None


def delete_verified(app: App, path: str) -> None:
    """Delete a file and confirm it is really gone from the phone."""
    app.backend.delete(path)
    if app.backend.exists(path):
        raise IOError("The iPhone did not remove this file. It is still there.")


def finish_free_space(app: App, job: Job) -> None:
    job.free_after = free_now(app)
    if app.library and job.free_after is not None:
        app.library["device"]["free"] = job.free_after


def run_scan(app: App, job: Job) -> None:
    try:
        def prog(n, where):
            job.files_done, job.current = n, where

        files = app.backend.scan(prog, job.cancel.is_set)
        if job.cancel.is_set():
            job.state, job.message = "cancelled", "Scan cancelled."
        else:
            info = app.backend.info()
            app.library = {"at": time.time(), "device": info, "files": files}
            job.files_total = job.files_done = len(files)
            job.state = "done"
    except DeviceError as e:
        job.state, job.message = "error", e.message
    except Exception as e:  # noqa: BLE001
        job.state, job.message = "error", f"{type(e).__name__}: {e}"
    job.finished = time.time()


def verify_copy(app: App, device_path: str, local: Path, size: int) -> str | None:
    """Return how the copy was verified ('sha1' or 'reread'), or None if it does not match."""
    if local.stat().st_size != size:
        return None
    local_hash = sha1_file(local)
    dev = app.backend.sha1(device_path)
    if dev is not None:
        return "sha1" if dev == local_hash else None
    # Device cannot hash for us: read the file back from the phone and compare.
    h = hashlib.sha1()
    for chunk in app.backend.read(device_path):
        h.update(chunk)
    return "reread" if h.digest() == local_hash else None


def run_transfer(app: App, job: Job, paths: list[str], dest: Path, delete_after: bool) -> None:
    job.free_before = free_now(app)
    try:
        stats = {}
        for p in paths:
            try:
                st = app.backend.stat(p)
                if not st["dir"]:
                    stats[p] = st
            except Exception:  # noqa: BLE001
                job.items.append({"path": p, "status": "failed", "error": "File not found on the iPhone."})
        job.files_total = len(paths)
        job.bytes_total = sum(s["size"] for s in stats.values())
        dest.mkdir(parents=True, exist_ok=True)
        need = job.bytes_total + 512 * 1024 * 1024
        free = shutil.disk_usage(dest).free
        if free < need:
            raise DeviceError("space", f"Not enough room on the laptop. Need {need / 1e9:.1f} GB, only {free / 1e9:.1f} GB free.")

        for p in paths:
            if job.cancel.is_set():
                break
            job.current = p
            if p not in stats:
                job.files_done += 1
                continue
            size, mtime = stats[p]["size"], stats[p]["mtime"]
            item = {"path": p, "size": size, "status": "failed", "error": None, "verified": None}
            try:
                local = safe_local_path(dest, p)
                local.parent.mkdir(parents=True, exist_ok=True)
                before = job.bytes_done
                if local.exists() and local.stat().st_size == size and verify_copy(app, p, local, size):
                    item["verified"] = "sha1"
                    job.bytes_done = before + size
                    already = True
                else:
                    already = False
                    part = local.with_name(local.name + ".part")
                    with open(part, "wb") as out:
                        for chunk in app.backend.read(p):
                            if job.cancel.is_set():
                                raise InterruptedError
                            out.write(chunk)
                            job.bytes_done += len(chunk)
                        out.flush()
                        os.fsync(out.fileno())
                    os.replace(part, local)
                    os.utime(local, (mtime, mtime))
                    item["verified"] = verify_copy(app, p, local, size)
                    if not item["verified"]:
                        local.unlink(missing_ok=True)
                        job.bytes_done = before
                        raise IOError("Copy did not match the original, so nothing was deleted.")
                if delete_after:
                    if is_deletable(p):
                        delete_verified(app, p)
                        item["status"] = "moved"
                        job.freed_bytes += size
                    else:
                        item["status"] = "copied"
                        item["error"] = "Copied. This location is read-only, so it stays on the iPhone."
                else:
                    item["status"] = "skipped" if already else "copied"
                    if already:
                        item["error"] = "Already on the laptop and verified."
            except InterruptedError:
                job.state, job.message = "cancelled", "Stopped. Nothing partial was kept."
                (safe_local_path(dest, p).with_name(Path(p).name + ".part")).unlink(missing_ok=True)
                break
            except DeviceError as e:
                item["error"] = e.message
                job.items.append(item)
                raise
            except Exception as e:  # noqa: BLE001
                item["error"] = str(e)
            job.items.append(item)
            job.files_done += 1
        if job.state == "running":
            job.state = "done"
    except DeviceError as e:
        job.state, job.message = "error", e.message
    except Exception as e:  # noqa: BLE001
        job.state, job.message = "error", f"{type(e).__name__}: {e}"
    finish_free_space(app, job)
    job.finished = time.time()
    if app.library:
        gone = {i["path"] for i in job.items if i["status"] in ("moved", "deleted")}
        if gone:
            app.library["files"] = [f for f in app.library["files"] if f[0] not in gone]


def run_delete(app: App, job: Job, paths: list[str]) -> None:
    job.free_before = free_now(app)
    try:
        job.files_total = len(paths)
        for p in paths:
            if job.cancel.is_set():
                job.state, job.message = "cancelled", "Stopped."
                break
            job.current = p
            item = {"path": p, "status": "failed", "error": None}
            try:
                if not is_deletable(p):
                    raise PermissionError("This location is protected and cannot be deleted from here.")
                st = app.backend.stat(p)
                if st["dir"]:
                    raise PermissionError("Folders are not deleted, only files.")
                delete_verified(app, p)
                item["status"], item["size"] = "deleted", st["size"]
                job.bytes_done += st["size"]
                job.freed_bytes += st["size"]
            except DeviceError:
                raise
            except Exception as e:  # noqa: BLE001
                item["error"] = str(e)
            job.items.append(item)
            job.files_done += 1
        if job.state == "running":
            job.state = "done"
    except DeviceError as e:
        job.state, job.message = "error", e.message
    except Exception as e:  # noqa: BLE001
        job.state, job.message = "error", f"{type(e).__name__}: {e}"
    finish_free_space(app, job)
    job.finished = time.time()
    if app.library:
        gone = {i["path"] for i in job.items if i["status"] == "deleted"}
        app.library["files"] = [f for f in app.library["files"] if f[0] not in gone]


def run_selftest(app: App, job: Job) -> None:
    """Prove that deleting frees space: write a temporary file, delete it, and watch the free-space reading."""
    size = int(job.meta.get("size", 64 * 1024 * 1024))
    path = f"/Downloads/Offload-test-{job.id}.bin"
    res = {"size": size, "steps": []}
    job.result = res
    job.files_total = 3

    def step(msg):
        res["steps"].append(msg)
        job.current = msg

    def wait_for(pred, seconds):
        t0 = time.time()
        while time.time() - t0 < seconds:
            v = free_now(app)
            if v is not None and pred(v):
                return v, time.time() - t0
            time.sleep(1.5)
        return free_now(app), seconds

    try:
        res["freeStart"] = free_now(app)
        if res["freeStart"] is not None and res["freeStart"] < size + 32 * 1024 * 1024:
            raise DeviceError("space", "The iPhone has too little free space to run this test. Delete something small by hand first, or try again later.")
        step("Creating a temporary test file on the iPhone")
        rnd = os.urandom(1024 * 1024)
        app.backend.write_new(path, (rnd for _ in range(size // len(rnd))))
        if not app.backend.exists(path):
            raise IOError("The test file did not appear on the iPhone.")
        job.files_done = 1
        res["freeAfterWrite"], _ = wait_for(lambda v: res["freeStart"] is None or v <= res["freeStart"] - size * 0.5, 12)
        step("Deleting the test file")
        delete_verified(app, path)
        job.files_done = 2
        step("Waiting for the iPhone to report the space as free")
        res["freeAfterDelete"], res["secondsToUpdate"] = wait_for(lambda v: res["freeAfterWrite"] is None or v >= res["freeAfterWrite"] + size * 0.8, 45)
        fw, fd, fs = res.get("freeAfterWrite"), res.get("freeAfterDelete"), res.get("freeStart")
        res["deleteRemovedFile"] = True
        res["writeShowedUp"] = fw is not None and fs is not None and fw <= fs - size * 0.5
        res["spaceReturned"] = fd is not None and fw is not None and fd >= fw + size * 0.8
        job.files_done = 3
        job.state = "done"
    except DeviceError as e:
        job.state, job.message = "error", e.message
    except Exception as e:  # noqa: BLE001
        try:
            if app.backend.exists(path):
                app.backend.delete(path)
        except Exception:  # noqa: BLE001
            pass
        job.state, job.message = "error", f"{type(e).__name__}: {e}"
    finish_free_space(app, job)
    job.finished = time.time()


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
ORIGIN_OK = re.compile(r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$|^https://[a-z0-9-]+(\.[a-z0-9-]+)*\.vercel\.app$")


def make_handler(app: App):
    class H(BaseHTTPRequestHandler):
        server_version = "iPhoneStorageManager/" + VERSION
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):  # quiet
            pass

        # -- helpers --
        def _origin(self) -> str | None:
            o = self.headers.get("Origin")
            if o and (ORIGIN_OK.match(o) or o in app.extra_origins):
                return o
            return None

        def _cors(self):
            o = self._origin()
            if o:
                self.send_header("Access-Control-Allow-Origin", o)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Token")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.send_header("Access-Control-Max-Age", "600")

        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").split(":")[0]
            return host in ("127.0.0.1", "localhost")

        def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._cors()
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, code: int, obj):
            self._send(code, json.dumps(obj).encode(), "application/json")

        def _authed(self, qs) -> bool:
            tok = self.headers.get("X-Token") or (qs.get("token") or [""])[0]
            return bool(tok) and hmac.compare_digest(tok, app.token)

        def _read_raw(self) -> None:
            """Always consume the request body so a kept-alive connection stays in sync."""
            n = int(self.headers.get("Content-Length") or 0)
            if n > 5_000_000:
                self.close_connection = True
                raise ValueError("body too large")
            self._raw = self.rfile.read(n) if n else b""

        def _body(self) -> dict:
            return json.loads(self._raw or b"{}")

        # -- verbs --
        def do_OPTIONS(self):
            self.send_response(204)
            self._cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            self._route("GET")

        def do_HEAD(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

        def _route(self, method: str):
            if not self._host_ok():
                return self._json(403, {"error": "bad host"})
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            path = u.path
            self._raw = b""
            try:
                self._read_raw()
                if path == "/api/ping":
                    return self._json(200, {"app": "iphone-storage-manager", "version": VERSION, "mock": app.backend.name == "mock"})
                if path.startswith("/api/"):
                    if not self._authed(qs):
                        return self._json(401, {"error": "Missing or wrong connection code."})
                    return self._api(method, path, qs)
                return self._static(path)
            except (BrokenPipeError, ConnectionResetError):
                return
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:  # noqa: BLE001
                return self._json(500, {"error": f"{type(e).__name__}: {e}"})

        # -- static UI --
        def _static(self, path: str):
            rel = "index.html" if path in ("/", "") else path.lstrip("/")
            f = (WEB_DIR / rel).resolve()
            if WEB_DIR.resolve() not in f.parents or not f.is_file():
                return self._send(404, b"Not found", "text/plain")
            ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
            self._send(200, f.read_bytes(), ctype)

        # -- API --
        def _api(self, method: str, path: str, qs):
            if path == "/api/status" and method == "GET":
                try:
                    return self._json(200, {"state": "connected", "device": app.backend.info(), "busy": app.busy()})
                except DeviceError as e:
                    return self._json(200, {"state": e.state, "message": e.message})

            if path == "/api/config" and method == "GET":
                dest = HOME / "iPhone-Transfer"
                probe = dest if dest.exists() else HOME
                return self._json(200, {"dest": str(dest), "laptopFree": shutil.disk_usage(probe).free, "platform": sys.platform})

            if path == "/api/library" and method == "GET":
                if not app.library:
                    return self._json(200, {"library": None})
                return self._json(200, {"library": app.library})

            if path == "/api/scan" and method == "POST":
                if any(j.state == "running" and j.kind == "scan" for j in app.jobs.values()):
                    return self._json(409, {"error": "A scan is already running."})
                job = Job("scan")
                app.jobs[job.id] = job
                threading.Thread(target=run_scan, args=(app, job), daemon=True).start()
                return self._json(200, job.public())

            if path == "/api/transfer" and method == "POST":
                b = self._body()
                paths = self._clean_paths(b.get("paths"))
                dest = Path(os.path.expanduser(str(b.get("dest") or HOME / "iPhone-Transfer")))
                if not dest.is_absolute():
                    return self._json(400, {"error": "Destination must be a full path."})
                if app.busy():
                    return self._json(409, {"error": "Another transfer is running."})
                job = Job("transfer", dest=str(dest))
                app.jobs[job.id] = job
                threading.Thread(target=run_transfer, args=(app, job, paths, dest, bool(b.get("deleteAfter"))), daemon=True).start()
                return self._json(200, job.public())

            if path == "/api/delete" and method == "POST":
                b = self._body()
                if b.get("confirm") != "DELETE":
                    return self._json(400, {"error": "Confirmation missing."})
                paths = self._clean_paths(b.get("paths"))
                if app.busy():
                    return self._json(409, {"error": "Another transfer is running."})
                job = Job("delete")
                app.jobs[job.id] = job
                threading.Thread(target=run_delete, args=(app, job, paths), daemon=True).start()
                return self._json(200, job.public())

            if path == "/api/selftest" and method == "POST":
                if app.busy():
                    return self._json(409, {"error": "Another transfer is running."})
                job = Job("selftest", size=int(self._body().get("size") or 64 * 1024 * 1024))
                app.jobs[job.id] = job
                threading.Thread(target=run_selftest, args=(app, job), daemon=True).start()
                return self._json(200, job.public())

            m = re.fullmatch(r"/api/jobs/([0-9a-f]+)(/cancel)?", path)
            if m:
                job = app.jobs.get(m.group(1))
                if not job:
                    return self._json(404, {"error": "No such job."})
                if m.group(2) and method == "POST":
                    job.cancel.set()
                return self._json(200, job.public())

            if path == "/api/media" and method == "GET":
                return self._media((qs.get("path") or [""])[0])

            if path == "/api/thumb" and method == "GET":
                return self._thumb((qs.get("path") or [""])[0], int((qs.get("w") or ["240"])[0]))

            if path == "/api/open-folder" and method == "POST":
                d = Path(os.path.expanduser(str(self._body().get("path") or "")))
                if not d.is_dir():
                    return self._json(404, {"error": "Folder does not exist yet."})
                if sys.platform == "darwin":
                    subprocess.Popen(["open", str(d)])
                elif sys.platform.startswith("win"):
                    os.startfile(str(d))  # type: ignore[attr-defined]
                else:
                    subprocess.Popen(["xdg-open", str(d)])
                return self._json(200, {"ok": True})

            return self._json(404, {"error": "Unknown endpoint."})

        def _clean_paths(self, raw) -> list[str]:
            if not isinstance(raw, list) or not raw:
                raise ValueError("No files selected.")
            out, seen = [], set()
            for p in raw:
                if not valid_device_path(p):
                    raise ValueError(f"Bad path: {p!r}")
                if p not in seen:
                    seen.add(p)
                    out.append(p)
            return out

        def _media(self, p: str):
            """Stream a file from the phone with HTTP Range support so <video> and <audio> can seek."""
            if not valid_device_path(p):
                return self._json(400, {"error": "bad path"})
            try:
                st = app.backend.stat(p)
            except Exception:  # noqa: BLE001
                return self._json(404, {"error": "File not found on the iPhone."})
            if st["dir"]:
                return self._json(400, {"error": "That is a folder."})
            size = st["size"]
            ctype = MEDIA_TYPES.get(posixpath.splitext(p)[1].lower(), "application/octet-stream")
            start, end, code = 0, size - 1, 200
            rng = self.headers.get("Range")
            if rng:
                m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
                if not m or (not m.group(1) and not m.group(2)):
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self._cors()
                    self.end_headers()
                    return
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                else:  # suffix range: last N bytes
                    start = max(0, size - int(m.group(2)))
                if start >= size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self._cors()
                    self.end_headers()
                    return
                code = 206
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1 if size else 0))
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Cache-Control", "private, max-age=60")
            self._cors()
            self.end_headers()
            if self.command == "HEAD" or size == 0:
                return
            for chunk in app.backend.read_range(p, start, end):
                self.wfile.write(chunk)

        def _video_poster(self, p: str, w: int, cached: Path):
            """One frame from the video, using ffmpeg against this helper's own /api/media (so no full download)."""
            url = f"http://127.0.0.1:{app.port}/api/media?token={app.token}&path={quote(p)}"
            for seek in ("1", "0"):
                try:
                    r = subprocess.run(
                        [FFMPEG, "-v", "error", "-ss", seek, "-i", url, "-frames:v", "1", "-vf", f"scale={w}:-2", "-f", "mjpeg", "-q:v", "5", "-"],
                        capture_output=True, timeout=25,
                    )
                except Exception:  # noqa: BLE001
                    return None
                if r.returncode == 0 and len(r.stdout) > 200:
                    cached.write_bytes(r.stdout)
                    return r.stdout
            return None

        def _thumb(self, p: str, w: int):
            if not valid_device_path(p):
                return self._json(400, {"error": "bad path"})
            w = max(64, min(w, 800))
            ext = posixpath.splitext(p)[1].lower()
            if ext in VIDEO_EXT:
                if not FFMPEG:
                    return self._send(204, b"", "image/jpeg")
                try:
                    st = app.backend.stat(p)
                except Exception:  # noqa: BLE001
                    return self._json(404, {"error": "gone"})
                key = hashlib.sha1(f"v|{p}|{st['size']}|{st['mtime']}|{w}".encode()).hexdigest()
                cached = app.thumb_dir / (key + ".jpg")
                data = cached.read_bytes() if cached.exists() else self._video_poster(p, w, cached)
                if not data:
                    return self._send(204, b"", "image/jpeg")
                return self._send(200, data, "image/jpeg", {"Cache-Control": "private, max-age=86400"})
            if ext not in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".bmp", ".tiff", ".tif"):
                return self._send(204, b"", "image/jpeg")
            try:
                st = app.backend.stat(p)
            except Exception:  # noqa: BLE001
                return self._json(404, {"error": "gone"})
            key = hashlib.sha1(f"{p}|{st['size']}|{st['mtime']}|{w}".encode()).hexdigest()
            cached = app.thumb_dir / (key + ".jpg")
            if cached.exists():
                return self._send(200, cached.read_bytes(), "image/jpeg", {"Cache-Control": "private, max-age=86400"})
            if st["size"] > THUMB_LIMIT:
                return self._send(204, b"", "image/jpeg")
            data = b"".join(app.backend.read(p))
            if Image is not None:
                try:
                    im = Image.open(io.BytesIO(data))
                    im = ImageOps.exif_transpose(im)
                    im.thumbnail((w, w))
                    buf = io.BytesIO()
                    im.convert("RGB").save(buf, "JPEG", quality=78)
                    cached.write_bytes(buf.getvalue())
                    return self._send(200, buf.getvalue(), "image/jpeg", {"Cache-Control": "private, max-age=86400"})
                except Exception:  # noqa: BLE001
                    return self._send(204, b"", "image/jpeg")
            if ext in (".jpg", ".jpeg", ".png", ".gif", ".webp") and len(data) < 6_000_000:
                return self._send(200, data, mimetypes.guess_type(p)[0] or "image/jpeg")
            return self._send(204, b"", "image/jpeg")

    return H


def load_token() -> str:
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    f = CONF_DIR / "token"
    if f.exists() and len(f.read_text().strip()) >= 16:
        return f.read_text().strip()
    tok = secrets.token_urlsafe(18)
    f.write_text(tok)
    try:
        f.chmod(0o600)
    except Exception:  # noqa: BLE001
        pass
    return tok


def main() -> None:
    ap = argparse.ArgumentParser(description="iPhone Storage Manager helper")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--mock", action="store_true", help="use a fake phone with sample files (no iPhone needed)")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--ui-url", default=DEFAULT_UI_URL, help="URL of the hosted UI, used for the link printed at startup")
    ap.add_argument("--allow-origin", action="append", default=[], help="extra browser origin allowed to call this helper")
    args = ap.parse_args()

    token = load_token()
    if args.mock:
        backend = MockBackend(CONF_DIR / "mock-phone")
    else:
        backend = RealBackend()
    app = App(backend, token, args.port, args.allow_origin)
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(app))
    srv.daemon_threads = True

    local = f"http://127.0.0.1:{args.port}/#token={token}"
    print("\n  iPhone Storage Manager" + ("  (demo phone)" if args.mock else ""))
    print("  ----------------------")
    print(f"  Open this in your browser:   {local}")
    if args.ui_url:
        print(f"  Or use the hosted app:       {args.ui_url}/#token={token}")
    print(f"  Connection code:             {token}")
    print("\n  Leave this window open while you use the app. Press Ctrl+C to quit.\n")
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(local)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n  Bye.")


if __name__ == "__main__":
    main()
