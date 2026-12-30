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

    def get(self, path, headers=None):
        client = HTTPConnection(*self.server.server_address, timeout=5)
        try:
            client.request("GET", path, headers=headers or {})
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

    def test_missing_pair_is_skipped(self):
        (self.folder / "take-02.ogg").unlink()
        self.assertEqual(
            json.loads(self.get("/api/jobs")[2]), {"items": [], "skipped": 1}
        )
        self.assertEqual(self.get(self.route + "take-02.wav")[0], 404)
