"""Build a profile from selected, independently conditioned speech jobs offline."""

import contextlib
import hashlib
import io
import json
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from comfy_bridge.__main__ import main, parser
from comfy_bridge.jobs import preflight

RATE = 44100


def digest(data):
    return hashlib.sha256(data).hexdigest()


class SelectedTakesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dest = self.root / "voices" / "윤슬"
        self.paths = [self.root / (str(i) * 32) / "take-02.wav" for i in (1, 2, 3)]
        self.args = ["--from-takes", *map(str, self.paths)]
        self.frames = [3 * RATE] * 3
        self.lines = ["Stay here.", "[shouts] Wait!", "[whispers] I know."]
        self.raw = [None] * 3
        self.receipts = [None] * 3
        for i in range(3):
            self.record(i)

    def record(self, i, *, rate=RATE, audio=None):
        path = self.paths[i]
        path.parent.mkdir(exist_ok=True)
        level = (i + 1) * 1000
        self.raw[i] = (struct.pack("<hh", level, -level) * ((self.frames[i]+1)//2))[:2*self.frames[i]]
        if audio is None:
            buf = io.BytesIO()
            with wave.open(buf, "wb") as clip:
                clip.setparams((1, 2, rate, 0, "NONE", ""))
                clip.writeframes(self.raw[i])
            audio = buf.getvalue()
        path.write_bytes(audio)
        info = {
            "language": "en", "text": self.lines[i], "reference_used": i != 0,
            "takes": [{"wav": path.name, "seed": 42 + i, "index": 2, "finish_reason": "stop", "warnings": []}],
        }
        if i:
            info["reference_sha256"] = digest(self.paths[0].read_bytes())
        job = path.parent.name
        self.receipts[i] = {
            "id": job, "task": "speech", "status": "completed", "info": info,
            "files": [{"filename": path.name, "subfolder": "comfy3d/" + job, "type": "output",
                       "bytes": len(audio), "sha256": digest(audio)}],
        }
        self.write_receipt(i)

    def write_receipt(self, i):
        self.paths[i].with_name("receipt.json").write_text(json.dumps(self.receipts[i]), encoding="utf-8")

    def create(self, *extra, expected=0, args=None):
        stdout = io.StringIO()
        with patch("comfy_bridge.__main__.settings") as settings, \
                patch("comfy_bridge.__main__.connect") as connect, contextlib.redirect_stdout(stdout):
            code = main(["voice", "create", str(self.dest), *(self.args if args is None else args), *extra])
        settings.assert_not_called()
        connect.assert_not_called()
        self.assertEqual(code, expected, stdout.getvalue())
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["ok"], expected == 0)
        return result

    def reject(self, *extra, args=None):
        result = self.create(*extra, expected=2, args=args)
        self.assertFalse(self.dest.exists())
        return result["error"]

    def test_exact_audio_transcript_provenance_and_reuse(self):
        self.receipts[1]["info"]["takes"][0]["warnings"] = ["peak_at_full_scale"]
        self.write_receipt(1)
        data = self.create()["data"]
        self.assertEqual({p.name for p in self.dest.iterdir()}, {"reference.wav", "voice.json", "sources.json"})
        self.assertEqual((data["seconds"], data["warnings"]), (9.2, []))
        self.assertEqual([s["role"] for s in data["sources"]], ["neutral", "strong", "soft"])
        self.assertEqual([s["seed"] for s in data["sources"]], [42, 43, 44])
        self.assertEqual([s["job"] for s in data["sources"]], [p.parent.name for p in self.paths])
        self.assertEqual([s["sha256"] for s in data["sources"]], [digest(p.read_bytes()) for p in self.paths])
        self.assertEqual(data["sources"][1]["warnings"], ["peak_at_full_scale"])
        provenance = json.loads((self.dest / "sources.json").read_bytes())
        self.assertEqual(provenance, {
            "schema_version": 1, "profile_sha256": data["profile_sha256"],
            "method": "from_takes", "origin": "speech_receipts",
            "sources": [
                {"role": role, "job": path.parent.name, "sha256": digest(path.read_bytes()), "index": 2,
                 "reference_used": i != 0,
                 **({"reference_sha256": digest(self.paths[0].read_bytes())} if i else {})}
                for i, (role, path) in enumerate(zip(("neutral", "strong", "soft"), self.paths))
            ],
        })
        audio = (self.dest / "reference.wav").read_bytes()
        self.assertEqual(data["reference_sha256"], digest(audio))
        with wave.open(io.BytesIO(audio), "rb") as clip:
            self.assertEqual(clip.getparams()[:3], (1, 2, RATE))
            self.assertEqual(clip.readframes(clip.getnframes()), bytes(8820).join(self.raw))
        params, uploads, _ = preflight(parser().parse_args(["speech", "Again.", "--profile", str(self.dest)]))
        self.assertEqual((params["language"], params["takes"]), ("en", 3))
        self.assertEqual(params["reference_text"], "Stay here. Wait! I know.")
        self.assertEqual(uploads, {"reference": audio})
        self.create(expected=2)
        self.assertEqual((self.dest / "reference.wav").read_bytes(), audio)

    def test_legacy_take_index_and_optional_provenance(self):
        del self.receipts[0]["info"]["takes"][0]["index"]
        self.write_receipt(0)
        self.create()
        sidecar = self.dest / "sources.json"
        self.assertEqual(json.loads(sidecar.read_bytes())["sources"][0]["index"], 2)
        sidecar.write_bytes(b"untrusted")
        params, uploads, _ = preflight(parser().parse_args(["speech", "Again.", "--profile", str(self.dest)]))
        self.assertEqual(params["reference_text"], "Stay here. Wait! I know.")
        self.assertEqual(uploads, {"reference": (self.dest / "reference.wav").read_bytes()})

    def test_duration_guidance_distinct_from_format(self):
        for frames in (RATE * 8 // 10, 15 * RATE + 1):
            self.frames[0] = frames
            self.record(0)
            error = self.reject()
            self.assertEqual(error["field"], "from_takes")
            self.assertIn("1-15 seconds", error["message"])
        self.record(0, rate=16000)
        self.assertIn("44.1 kHz", self.reject()["message"])
        self.frames[1] = 15 * RATE + 1
        self.frames[0] = 3 * RATE
        for i in range(3):
            self.record(i)
        self.assertIn("15 seconds", self.reject()["message"])

    def test_boundaries_include_gaps_and_spaces(self):
        self.frames[2] = 9 * RATE - 8820 + 1
        self.record(2)
        self.reject()
        self.frames[2] -= 1
        self.lines[2] = "a" * (301 - len("Stay here. Wait! "))
        self.record(2)
        error = self.reject()
        self.assertEqual(error["field"], "from_takes")
        self.assertIn("300", error["message"])
        self.assertNotIn("--reference-text", error["message"])
        self.lines[2] = self.lines[2][:-1]
        self.record(2)
        data = self.create()["data"]
        self.assertEqual(data["seconds"], 15)
        self.assertEqual(data["warnings"], ["outside_target_duration"])

    def test_take_name_follows_client_filesystem(self):
        alternate = self.paths[0].with_name("Take-02.WAV")
        flags = ["--from-takes", str(alternate), *self.args[2:]]
        if alternate.is_file() and alternate.samefile(self.paths[0]):
            data = self.create(args=flags)["data"]
            self.assertEqual(data["sources"][0]["wav"], "take-02.wav")
        else:
            self.reject(args=flags)

    def test_short_expression_preserved(self):
        self.frames[1] = RATE // 2
        self.record(1)
        data = self.create()["data"]
        self.assertEqual((data["seconds"], data["warnings"]), (6.7, ["outside_target_duration"]))

    def test_outer_whitespace_and_tag_boundaries_survive_old_receipts(self):
        self.lines[1] = "Stop[shouts]right there!"
        self.record(1)
        for i in range(3):
            self.receipts[i]["info"]["options"] = {"text": "\t " + self.lines[i] + "\r\n"}
            self.write_receipt(i)
        self.create()
        fields = json.loads((self.dest / "voice.json").read_text(encoding="utf8"))
        self.assertEqual(fields["reference_text"], "Stay here. Stop right there! I know.")

    def test_check_reference_transcript_if_recorded(self):
        info = self.receipts[1]["info"]
        info["reference_text_sha256"] = digest(b"Wrong transcript.")
        self.write_receipt(1)
        self.assertIn("transcript", self.reject()["message"])
        info["reference_text_sha256"] = digest(b"Stay here.")
        self.write_receipt(1)
        self.create()

    def test_quoted_neutral_cue_and_matching_transcript(self):
        self.lines[0] = '"[calm] Stay here."'
        self.record(0)
        for i in (1, 2):
            self.receipts[i]["info"]["reference_text_sha256"] = digest(b'"Stay here."')
            self.write_receipt(i)
        self.create()
        fields = json.loads((self.dest / "voice.json").read_bytes())
        self.assertEqual(fields["reference_text"], '"Stay here." Wait! I know.')

    def test_neutral_cue_before_elision_matches_spoken_transcript(self):
        self.lines[0] = "Wait [pause] ’til dawn."
        self.record(0)
        for i in (1, 2):
            self.receipts[i]["info"]["reference_text_sha256"] = digest("Wait ’til dawn.".encode())
            self.write_receipt(i)
        self.create()
        fields = json.loads((self.dest / "voice.json").read_bytes())
        self.assertEqual(fields["reference_text"], "Wait ’til dawn. Wait! I know.")

    def test_block_silent_and_short_expressions_even_with_legacy_receipts(self):
        original = self.paths[1].read_bytes()
        self.record(1, audio=original[:44] + bytes(len(original)-44))
        self.assertIn("strong", self.reject()["message"])
        self.frames[1] = round(.2667 * RATE)
        for text in ("엄마, 나 오늘 혼자 자전거 탔어!", "The tide is coming in. Get back to the shore!"):
            self.lines[1] = text
            self.record(1)
            self.assertIn("too short", self.reject()["message"])
        short = self.raw[1]
        self.frames[1] = RATE * 3
        self.record(1, audio=original[:44] + short + bytes(len(original)-44-len(short)))
        self.assertIn("too short", self.reject()["message"])

    def test_refuse_ambiguous_or_incomplete_inputs(self):
        for args in [self.args[:-1], [*self.args, "--reference", str(self.paths[0])],
                     [*self.args, "--language", "en"], [*self.args, "--reference-text", "Override."],
                     [*self.args[:-1], self.args[-2]], [self.args[0], *reversed(self.args[1:])]]:
            self.reject(args=args)
        self.record(2, audio=self.paths[1].read_bytes())
        self.reject()
        self.record(2, rate=16000)
        self.reject()
        self.record(2, audio=self.paths[1].read_bytes()[:-4])
        self.reject()
        self.record(2)
        self.paths[2].write_bytes(self.paths[1].read_bytes())
        self.reject()
        self.record(2)
        receipt = self.paths[2].with_name("receipt.json")
        for raw in (b"{", b"[]", b" " * (256 * 1024 + 1)):
            receipt.write_bytes(raw)
            self.reject()
        receipt.unlink()
        self.reject()

    def test_reject_inconsistent_receipts_or_chained_references(self):
        for i, section, changes in [
            (0, "info", {"reference_used": True}), (0, "info", {"reference_sha256": "0" * 64}),
            (2, "info", {"reference_sha256": digest(self.paths[1].read_bytes())}),
            (2, "info", {"reference_used": False}), (1, "info", {"language": "ko"}),
            (1, "info", {"text": "[shout]"}), (2, "info", {"text": "[unclosed"}),
            (2, "info", {"options": {"text": "Different."}}),
            (0, "info", {"options": {"text": "Stay  here."}}),
            (1, "info", {"options": {"text": None}}),
            (2, "take", {"warnings": ["near_silent"]}), (2, "take", {"warnings": ["short_for_text"]}),
            (1, "job", {"status": "failed"}), (1, "job", {"task": "rig"}),
            (2, "take", {"warnings": ["generation_limit"]}), (2, "take", {"finish_reason": "length"}),
            (1, "take", {"seed": True}), (1, "take", {"wav": "other.wav"}),
            (0, "take", {"index": True}), (1, "take", {"index": 5}),
            (1, "file", {"bytes": 1}), (1, "file", {"sha256": "0" * 64}),
        ]:
            with self.subTest(section=section, changes=changes):
                self.record(i)
                job = self.receipts[i]
                item = {"job": job, "info": job["info"], "take": job["info"]["takes"][0],
                        "file": job["files"][0]}[section]
                item.update(changes)
                self.write_receipt(i)
                self.reject()
                self.record(i)

    def test_linked_take_rejected(self):
        path = self.paths[1]
        moved = path.rename(self.root / "linked.wav")
        try:
            path.symlink_to(moved)
        except OSError:
            self.skipTest("Symbolic links require permission on this system.")
        self.reject()
