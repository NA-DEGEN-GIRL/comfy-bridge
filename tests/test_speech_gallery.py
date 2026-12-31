"""Exercise speech receipts and audio downloads on a loopback-only gallery."""

import hashlib
import io
import json
import tempfile
import threading
import unittest
import wave
from http.client import HTTPConnection
from pathlib import Path

from comfy_bridge.gallery import serve


def speech_fixture(root, count=2):
    rid = "b" * 32
    folder = root / rid
    folder.mkdir()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(48000))
    files, takes = [], []
    for index in range(1, count + 1):
        stem = f"take-{index:02}"
        takes.append(
            {
                "index": index,
                "seed": 41 + index,
                "wav": stem + ".wav",
                "ogg": stem + ".ogg",
                "seconds": 1.0,
                "generation_seconds": 0.8,
                "warnings": ["check duration"] if index == 2 else [],
            }
        )
        for suffix, content in ((".wav", buf.getvalue()), (".ogg", b"OggS fixture")):
            name = stem + suffix
            (folder / name).write_bytes(content)
            files.append(
                {
                    "filename": name,
                    "subfolder": "comfy3d/" + rid,
                    "type": "output",
                    "bytes": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
            )
    receipt = {
        "id": rid,
        "task": "speech",
        "status": "completed",
        "files": files,
        "info": {
            "model": "ZONOS3-Small",
            "language": "ko",
            "text": "조용히 따라와.",
            "takes": takes,
        },
    }
    (folder / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    return folder, receipt


class SpeechGalleryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.folder, self.job = speech_fixture(root)
        self.route = "/asset/" + self.job["id"] + "/"
        self.server = serve(root, 0, assets={"/": b"viewer"})
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def get(self, path, headers=None, method="GET"):
        client = HTTPConnection(*self.server.server_address, timeout=5)
        try:
            client.request(method, path, headers=headers or {})
            response = client.getresponse()
            return response.status, response.headers, response.read()
        finally:
            client.close()

    def test_preview_serves_both_formats_and_preserves_takes(self):
        _, headers, _ = self.get("/")
        self.assertIn("media-src 'self';", headers["Content-Security-Policy"])
        items = json.loads(self.get("/api/jobs")[2])["items"]
        self.assertEqual(items[0]["info"], self.job["info"])
        for take in items[0]["info"]["takes"]:
            for fmt in ("wav", "ogg"):
                name = take[fmt]
                status, headers, content = self.get(self.route + name)
                self.assertEqual(status, 200)
                self.assertEqual(headers["Content-Type"], "audio/" + fmt)
                self.assertNotIn("Content-Disposition", headers)
                self.assertEqual(content, (self.folder / name).read_bytes())

    def test_audio_is_local_listed_and_verified_on_every_read(self):
        (self.folder / "private.wav").write_bytes(b"private")
        self.assertEqual(self.get(self.route + "private.wav")[0], 404)
        for name in ("take-01.wav", "take-02.ogg"):
            path = self.route + name
            self.assertEqual(self.get(path, {"Sec-Fetch-Site": "cross-site"})[0], 403)
            self.assertEqual(self.get(path)[0], 200)
            file = self.folder / name
            file.write_bytes(bytes(file.stat().st_size))
            self.assertEqual(self.get(path)[0], 409)
            self.assertEqual(self.get(path, {"Range": "bytes=0-1"})[0], 409)
            self.assertEqual(self.get(path, method="HEAD")[0], 409)

    def test_head_and_seeking(self):
        for path in ["/", "/api/jobs", self.route + "receipt.json"]:
            status, headers, body = self.get(path, method="HEAD")
            self.assertEqual((status, body), (200, b""))
            self.assertEqual(int(headers["Content-Length"]), len(self.get(path)[2]))
        for name in ["take-01.wav", "take-02.ogg"]:
            path = self.route + name
            raw = (self.folder / name).read_bytes()
            size = len(raw)
            status, headers, body = self.get(path, method="HEAD")
            self.assertEqual((status, body), (200, b""))
            self.assertEqual(headers["Accept-Ranges"], "bytes")
            self.assertEqual(int(headers["Content-Length"]), size)
            for spec, start, stop in [("0-1", 0, 2), ("2-", 2, size), ("-3", size-3, size),
                                      ("1-999999", 1, size), ("-999999", 0, size)]:
                status, headers, body = self.get(path, {"Range": "bytes=" + spec})
                self.assertEqual((status, body), (206, raw[start:stop]))
                self.assertEqual(headers["Content-Range"], f"bytes {start}-{stop-1}/{size}")
                self.assertEqual(int(headers["Content-Length"]), len(body))
            for spec in [f"{size}-", "2-1", "-0", "-", "1-2,4-5", "nonsense", "9"*5000 + "-"]:
                status, headers, body = self.get(path, {"Range": "bytes=" + spec})
                self.assertEqual((status, body, headers["Content-Range"]), (416, b"", f"bytes */{size}"))
            self.assertEqual(self.get(path, {"Range": "bytes=0-1", "Sec-Fetch-Site": "cross-site"})[0], 403)
            self.assertEqual(self.get(path, {"Range": "bytes=0-1", "If-Range": '"old"'})[0], 200)

    def test_missing_pair_is_skipped(self):
        (self.folder / "take-02.ogg").unlink()
        self.assertEqual(
            json.loads(self.get("/api/jobs")[2]), {"items": [], "skipped": 1}
        )
        self.assertEqual(self.get(self.route + "take-02.wav")[0], 404)
