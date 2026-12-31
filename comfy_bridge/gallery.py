"""Read-only local viewer. No gateway connection or arbitrary path serving."""

import base64
import hashlib
import io
import json
import os
import re
import socket
import tarfile
import tempfile
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlsplit

from . import BridgeError
from .artifacts import manifest
from .config import user_dir

DIST = "three-0.180.0.tgz"
INTEGRITY = "o+qycAMZrh+TsE01GqWUxUIKR1AL0S8pq7zDkYOQw8GqfX8b8VoCKYUoHbhiX5j+7hr8XsuHDVU6+gkQJQKg9w=="
LIBRARY = {
    "LICENSE",
    "build/three.module.min.js",
    "build/three.core.min.js",
    "examples/jsm/controls/OrbitControls.js",
    "examples/jsm/loaders/GLTFLoader.js",
    "examples/jsm/utils/BufferGeometryUtils.js",
    "examples/jsm/environments/RoomEnvironment.js",
}
UI = ("index.html", "scene.js", "app.js", "style.css")
ASSET_MIME = {
    ".glb": "model/gltf-binary",
    ".json": "application/json",
    ".png": "image/png",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
}
MIME = {
    **ASSET_MIME,
    ".css": "text/css",
    ".js": "text/javascript",
    ".html": "text/html; charset=utf-8",
}


def checked(data):
    if base64.b64encode(hashlib.sha512(data).digest()).decode() != INTEGRITY:
        raise BridgeError(
            "VIEWER_INTEGRITY", "Unexpected Three.js archive hash.", exit_code=5
        )
    return data


def install_assets(archive=None):
    if archive:
        data = Path(archive).read_bytes()
    else:
        url = "https://registry.npmjs.org/three/-/" + DIST
        try:
            with urllib.request.urlopen(url, timeout=90) as r:
                data = r.read(20 * 1024**2)
        except OSError as exc:
            raise BridgeError(
                "VIEWER_DOWNLOAD",
                "Cannot download the pinned viewer. Try --archive PATH.",
                exit_code=3,
            ) from exc
    checked(data)
    target = user_dir("state") / "gallery" / DIST
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
        tmp.write(data)
    try:
        os.replace(tmp.name, target)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return {"installed": DIST, "integrity": "verified", "offline_ready": True}


def resources():
    path = user_dir("state") / "gallery" / DIST
    if not path.is_file():
        raise BridgeError(
            "VIEWER_ASSETS",
            "Install the optional offline renderer first.",
            next_command="comfy-bridge gallery --setup",
        )
    resources = {}
    raw = checked(path.read_bytes())
    with tarfile.open(mode="r:gz", fileobj=io.BytesIO(raw)) as archive:
        for filename in LIBRARY:
            entry = archive.getmember("package/" + filename)
            if not entry.isfile():
                raise ValueError("Invalid viewer package")
            body = archive.extractfile(entry).read()
            body = body.replace(
                b"from 'three'", b"from '/lib/build/three.module.min.js'"
            )
            resources["/lib/" + filename] = body
    for filename in UI:
        resources["/" + filename] = (
            files("comfy_bridge").joinpath("web", filename).read_bytes()
        )
    resources["/"] = resources["/index.html"]
    return resources


def sane_file(path, root):
    return (
        path.is_file()
        and not path.is_symlink()
        and path.resolve() == path
        and path.is_relative_to(root)
    )


def read_json(path, root, max_bytes):
    if not sane_file(path, root) or path.stat().st_size > max_bytes:
        raise ValueError("Unexpected JSON source")
    return json.loads(
        path.read_text(encoding="utf-8-sig"),
        parse_constant=lambda s: (_ for _ in ()).throw(ValueError(s)),
    )


def scan(root):
    catalog = []
    routes = {}
    invalid = 0
    for child in root.iterdir():
        if (
            child.name.startswith(".")
            or child.is_symlink()
            or not child.is_dir()
            or child.resolve() != child
        ):
            continue
        path = child / "receipt.json"
        if not path.is_file():
            continue
        try:
            job = read_json(path, root, 2048 * 1024)
            entries = manifest(job)
            rid = job["id"]
            if any(row["id"] == rid for row in catalog):
                continue
            meta = job.get("info", {})
            if not isinstance(meta, dict) or not isinstance(job.get("task"), str):
                raise TypeError()
            table = {}
            for f in entries:
                target = child / f["filename"]
                if not sane_file(target, root) or target.stat().st_size != f["bytes"]:
                    raise ValueError()
                table["/asset/" + rid + "/" + f["filename"]] = (target, f["sha256"])
            table["/asset/" + rid + "/receipt.json"] = (
                path,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
            art = root / ".gallery"
            labels = art / (rid + ".json")
            note = read_json(labels, root, 64 * 1024) if labels.is_file() else {}
            if not isinstance(note, dict):
                raise TypeError()
            for suf in (".webp", ".png", ".motion.json", ".input.png"):
                file = art / (rid + suf)
                if sane_file(file, root) and file.stat().st_size < 50 * 1024**2:
                    table["/extra/" + rid + suf] = (file, None)
            row = {
                "id": rid,
                "task": job["task"],
                "info": meta,
                "note": note,
                "files": [
                    {"filename": f["filename"], "bytes": f["bytes"]} for f in entries
                ],
                "extra": [key for key in table if key.startswith("/extra/")],
                "started": float(job.get("started", 0)),
                "submitted": float(job.get("submitted", 0)),
                "finished": float(job.get("finished", 0)),
            }
            json.dumps(row, allow_nan=False)
            catalog.append(row)
            routes.update(table)
        except (
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            RecursionError,
            OSError,
            BridgeError,
            OverflowError,
        ):
            invalid += 1
    catalog.sort(key=lambda row: row["finished"], reverse=True)
    return {"items": catalog, "skipped": invalid}, routes


class GalleryServer(ThreadingHTTPServer):
    # A browser may request several dozen thumbnails while opening a pair of meshes.
    request_queue_size = 64
    # Windows SO_REUSEADDR can route requests to a different results folder.
    allow_reuse_address = os.name != "nt"
    allow_reuse_port = False

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def _byte_range(value, size):
    """Return a half-open slice for a single HTTP byte range."""
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", value.strip(), re.I)
    if not match or not any(match.groups()):
        return None
    first, last = match.groups()
    if first:
        start = int(first)
        stop = min(int(last) + 1, size) if last else size
    else:
        start, stop = max(0, size - int(last)), size
    return (start, stop) if start < stop else None


class GalleryHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def fail(self, n):
        self.send_response(n)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def start(self, mime, n, download=None, *, status=200, content_range=None):
        self.send_response(status)
        if mime in ("audio/wav", "audio/ogg"):
            self.send_header("Accept-Ranges", "bytes")
        if content_range:
            self.send_header("Content-Range", content_range)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(n))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self' blob: data:; img-src 'self' blob: data:; media-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        )
        if download:
            self.send_header(
                "Content-Disposition", 'attachment; filename="' + download + '"'
            )
        self.end_headers()

    def do_GET(self):
        try:
            self.respond()
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            return
        except (OSError, ValueError):
            self.fail(404)

    do_HEAD = do_GET

    def respond(self):
        s = self.server
        host = "127.0.0.1:" + str(s.server_port)
        if (
            self.headers.get("Host") != host
            or self.headers.get("Origin", "http://" + host) != "http://" + host
        ):
            return self.fail(403)
        path = urlsplit(self.path).path
        if self.headers.get("Sec-Fetch-Site") == "cross-site" and not (
            path == "/" and self.headers.get("Sec-Fetch-Mode") == "navigate"
        ):
            return self.fail(403)
        if path == "/api/jobs":
            with s.index_lock:
                items, s.routes = scan(s.root)
            raw = json.dumps(
                items, allow_nan=False, ensure_ascii=False, separators=(",", ":")
            ).encode()
            self.start("application/json", len(raw))
            if self.command != "HEAD":
                self.wfile.write(raw)
            return
        if path in s.assets:
            body = s.assets[path]
            self.start(
                MIME.get(
                    Path(path or "/").suffix,
                    "text/html; charset=utf-8" if path == "/" else "text/plain",
                ),
                len(body),
            )
            if self.command != "HEAD":
                self.wfile.write(body)
            return
        route = s.routes.get(path)
        if route is None:
            return self.fail(404)
        file, digest = route
        if not sane_file(file, s.root):
            return self.fail(404)
        with file.open("rb") as stream:
            if digest and hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                # Windows clients may replace a stale file as soon as they see the 409.
                stream.close()
                return self.fail(409)
            # A manifest cannot turn a result file into executable code or HTML.
            mime = ASSET_MIME.get(file.suffix.lower(), "application/octet-stream")
            size = os.fstat(stream.fileno()).st_size
            start, stop = 0, size
            ranges = self.headers.get_all("Range")
            if (self.command == "GET" and mime in ("audio/wav", "audio/ogg")
                    and ranges and "If-Range" not in self.headers):
                bounds = _byte_range(",".join(ranges), size)
                if bounds is None:
                    return self.start(mime, 0, status=416, content_range=f"bytes */{size}")
                start, stop = bounds
                self.start(mime, stop - start, status=206, content_range=f"bytes {start}-{stop-1}/{size}")
            else:
                self.start(mime, size, file.name if mime == "application/octet-stream" else None)
            if self.command == "HEAD":
                return
            stream.seek(start)
            remaining = stop - start
            while remaining and (chunk := stream.read(min(remaining, 1024**2))):
                self.wfile.write(chunk)
                remaining -= len(chunk)


def serve(root, port, assets=None):
    root = Path(root).resolve()
    if not root.is_dir():
        raise BridgeError(
            "INVALID_INPUT", "Choose an existing results folder with --root."
        )
    if assets is None:
        assets = resources()
    try:
        s = GalleryServer(("127.0.0.1", port), GalleryHandler)
    except OSError as exc:
        raise BridgeError(
            "VIEWER_PORT", "Choose a free --listen-port.", exit_code=3
        ) from exc
    s.root = root
    s.assets = assets
    s.index_lock = threading.Lock()
    _, s.routes = scan(root)
    return s


def start(args):
    if args.setup or args.archive:
        return install_assets(args.archive)
    return serve(args.root, args.listen_port)
