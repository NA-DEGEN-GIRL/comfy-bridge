"""Speech command discovery and validation without a gateway or model."""

import contextlib
import hashlib
import io
import json
import shlex
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from comfy_bridge.__main__ import main, parser
from comfy_bridge.jobs import preflight
from comfy_bridge.speech_quality import spoken_words, take_quality
from comfy_bridge.workflows import catalog

GRAPHS = Path(__file__).resolve().parents[1] / "workflows" / "3d"


def pcm(*, channels=1, width=2, rate=16000, frames=None):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as clip:
        clip.setparams((channels, width, rate, 0, "NONE", ""))
        count = frames if frames is not None else rate
        period = b"".join((v << (width * 8 - 8)).to_bytes(width, "little", signed=True) * channels
                          for v in (4, -4))
        clip.writeframes((period * ((count + 1) // 2))[:count * channels * width])
    return buf.getvalue()


class SpeechTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "clip.wav"
        self.path.write_bytes(pcm())
        self.ref = ["--reference", str(self.path), "--reference-text", "오랜만이야."]
        self.profile = self.path.parent / "voices" / "아리아 1"
        self.parser = parser()

    def check(self, *args):
        return preflight(self.parser.parse_args(["speech", *args]))

    def invalid(self, *args):
        out = io.StringIO()
        with patch("comfy_bridge.__main__.connect") as connect, contextlib.redirect_stdout(out):
            code = main(["speech", *args, "--transport", "direct"])
        self.assertEqual(code, 2, out.getvalue())
        connect.assert_not_called()
        result = json.loads(out.getvalue())
        self.assertEqual(result["data"], {"submitted": False})
        self.assertIn(result["error"]["code"], ("USAGE", "INVALID_INPUT"))
        return result["error"]

    def test_catalog_help_and_api_examples(self):
        self.assertIn("voice create", catalog()["commands"]["voice"])
        spec = catalog()["tasks"]["speech"]
        self.assertEqual(spec["model"], "ZONOS3-Small")
        self.assertEqual(spec["node"], "Comfy3D_speech")
        inputs = spec["inputs"]
        self.assertEqual([key for key, field in inputs.items() if field["required"]], ["text"])
        self.assertTrue(inputs["text"]["positional"])
        self.assertEqual(inputs["reference_text"]["cli"], "--reference-text")
        self.assertEqual(inputs["reference"]["extensions"], [".wav"])
        self.assertTrue(inputs["profile"]["client_only"])
        self.assertEqual(inputs["profile"]["conflicts_with"], ["reference", "reference_text"])
        self.assertEqual(inputs["language"]["choices"], ["ko", "en"])
        self.assertEqual(inputs["voice"]["choices"], ["female", "male", "any"])
        limits = spec["constraints"]
        self.assertEqual(limits["requires_together"], ["reference", "reference_text"])
        self.assertEqual(limits["take_seed_modulus"], 2**31)
        self.assertEqual(limits["hybrid_free_vram_gib"], 28)
        self.assertEqual(limits["resident_cuda_free_vram_gib"], 48)
        self.assertEqual(limits["formats_per_take"], ["wav", "ogg"])
        self.assertEqual(limits["receipt"], "info.takes")
        self.assertFalse(limits["automatic_selection"])
        self.assertEqual(inputs["takes"]["default_with_reference"], 3)
        self.assertEqual(limits["recurring_voice"]["target_seconds"], [8, 13])
        self.assertIn("--from-takes", catalog()["commands"]["voice"])

        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            self.parser.parse_args(["speech", "--help"])
        self.assertIn("info.takes", out.getvalue())
        for example in spec["examples"].values():
            self.assertIn(example, out.getvalue())
            command, task, *args = shlex.split(example)
            self.assertEqual((command, task), ("comfy-bridge", "speech"))
            if "--profile" in args:
                self.create(*self.ref)
                args[args.index("--profile") + 1] = str(self.profile)
            if "--reference" in args:
                args[args.index("--reference") + 1] = str(self.path)
            self.check(*args)
        self.assertIn("workflows/3d/speech-reference.json", catalog()["examples_only"])
        graph = json.loads((GRAPHS / "speech-reference.json").read_text(encoding="utf-8"))["1"]
        params, uploads, deps = self.check("다시 만났네.", *self.ref)
        self.assertEqual(deps, {})
        self.assertEqual(uploads, {"reference": self.path.read_bytes()})
        self.assertEqual(graph["class_type"], spec["node"])
        self.assertEqual(graph["inputs"], dict(params, reference=self.path.name, request_id=""))

    def create(self, *args, expected=0):
        out = io.StringIO()
        with patch("comfy_bridge.__main__.settings") as settings, \
                patch("comfy_bridge.__main__.connect") as connect, contextlib.redirect_stdout(out):
            code = main(["voice", "create", str(self.profile), *args, "--json"])
        self.assertEqual(code, expected, out.getvalue())
        settings.assert_not_called()
        connect.assert_not_called()
        result = json.loads(out.getvalue())
        self.assertEqual(result["ok"], expected == 0)
        return result["data"]

    def test_casting_and_dialogue_defaults_and_overrides(self):
        self.create(*self.ref)
        for flags, default in [([], 5), (self.ref, 3), (["--profile", str(self.profile)], 3)]:
            with self.subTest(flags=flags):
                self.assertEqual(self.check("Hi!", *flags)[0]["takes"], default)
                for n in (1, 5, 10):
                    params, _, _ = self.check("Hi!", *flags, "--takes", str(n))
                    self.assertEqual(params["takes"], n)
        _, uploads, _ = self.check("Hi!", *self.ref)
        self.path.write_bytes(b"replaced")
        self.assertEqual(uploads["reference"], pcm())

    def test_voice_profile_portable_and_verified_snapshot(self):
        saved = self.create(*self.ref)
        self.assertEqual(Path(saved["folder"]), self.profile)
        self.assertEqual(saved["language"], "ko")
        self.assertEqual(saved["reference_sha256"], hashlib.sha256(pcm()).hexdigest())
        self.assertEqual({x.name for x in self.profile.iterdir()}, {"reference.wav", "voice.json", "sources.json"})
        provenance = json.loads((self.profile / "sources.json").read_bytes())
        self.assertEqual(provenance, {
            "schema_version": 1, "profile_sha256": saved["profile_sha256"],
            "method": "import", "origin": "unknown",
            "sources": [{"role": "reference", "sha256": saved["reference_sha256"]}],
        })
        manifest = json.loads((self.profile / "voice.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest, {
            "language": "ko", "reference_text": "오랜만이야.", "schema_version": 1,
            "reference_sha256": saved["reference_sha256"], "profile_sha256": saved["profile_sha256"],
        })
        self.path.unlink()
        moved = self.profile.rename(self.path.parent / "new location")
        params, uploads, _ = self.check("어서 와.", "--profile", str(moved), "--direction", "밝게")
        (moved / "reference.wav").write_bytes(pcm(channels=2))
        self.assertEqual(uploads, {"reference": pcm()})
        self.assertNotIn("profile", params)
        self.assertEqual(params["reference_text"], "오랜만이야.")
        self.assertEqual(params["direction"], "밝게")
        self.assertEqual(params["language"], "ko")

    def test_reject_new_reference_cues_but_load_verified_legacy_profile(self):
        text = '"[whispers] 조용히 따라와."'
        error = self.invalid("[shouts] 지금!", *self.ref[:-1], text)
        self.assertEqual(error["field"], "reference_text")
        self.assertIn("Remove [acting cues]", error["message"])
        self.create(*self.ref[:-1], text, expected=2)
        self.assertFalse(self.profile.exists())

        self.create(*self.ref)
        (self.profile / "sources.json").unlink()
        manifest = self.profile / "voice.json"
        fields = json.loads(manifest.read_bytes())
        fields.pop("profile_sha256")
        fields["reference_text"] = text
        canonical = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()
        fields["profile_sha256"] = hashlib.sha256(canonical).hexdigest()
        original = json.dumps(fields).encode()
        manifest.write_bytes(original)
        params, uploads, _ = self.check("[shouts] 지금!", "--profile", str(self.profile))
        self.assertEqual((params["text"], params["reference_text"]), ("[shouts] 지금!", '"조용히 따라와."'))
        self.assertEqual(uploads, {"reference": pcm()})
        self.assertEqual(manifest.read_bytes(), original)
        fields["reference_text"] = text.replace("[whispers]", "[shouts]")
        manifest.write_text(json.dumps(fields), encoding="utf8")
        self.assertEqual(self.invalid("Hi!", "--profile", str(self.profile))["field"], "profile")

    def test_sidecar_write_failure_removes_incomplete_profile(self):
        original = Path.open

        def failing_open(path, *args, **kwargs):
            if path.name == "sources.json":
                raise OSError("Test write failure")
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", failing_open):
            self.create(*self.ref, expected=5)
        self.assertFalse(self.profile.exists())

    def test_voice_profile_language_and_conflicts(self):
        self.create(*self.ref[:-1], "Hello.", "--language", "en")
        opts = ["--profile", str(self.profile)]
        for extra in ([], ["--language", "en"]):
            params, _, _ = self.check("Hi!", *opts, *extra)
            self.assertEqual(params["language"], "en")
        for extra in (self.ref, self.ref[:2], self.ref[2:], ["--language", "ko"]):
            self.invalid("Hi!", *opts, *extra)

    def test_voice_profile_bad_source_and_no_clobber(self):
        for args in (self.ref[:2], self.ref[2:], [*self.ref[:-1], "[laughs]"], [*self.ref[:-1], "x" * 301]):
            self.create(*args, expected=2)
        self.path.write_bytes(b"bad")
        self.create(*self.ref, expected=2)
        self.assertFalse(self.profile.exists())
        self.path.write_bytes(pcm())
        self.create(*self.ref)
        self.path.write_bytes(pcm(channels=2))
        self.create(*self.ref, expected=2)
        self.assertEqual((self.profile / "reference.wav").read_bytes(), pcm())

    def test_invalid_profile_never_connects_or_falls_back(self):
        self.invalid("안녕.", "--profile", "")
        opts = ["안녕.", "--profile", str(self.profile)]
        self.invalid(*opts)
        self.create(*self.ref)
        manifest = self.profile / "voice.json"
        original = json.loads(manifest.read_bytes())
        for changed in [
            b"{}", b"[0]", b"\xff", b" " * 9000,
            *[json.dumps(dict(original, **fields)).encode() for fields in (
                {"schema_version": True}, {"language": "en"}, {"reference_text": "반가워."},
                {"reference_text": None}, {"reference_sha256": "0" * 64}, {"profile_sha256": ""},
                {"reference": "../other.wav"},
            )],
        ]:
            manifest.write_bytes(changed)
            self.assertEqual(self.invalid(*opts)["field"], "profile")
        manifest.write_text(json.dumps(original), encoding="utf-8")
        wav = self.profile / "reference.wav"
        wav.write_bytes(b"invalid")
        self.assertEqual(self.invalid(*opts)["field"], "profile")
        wav.write_bytes(pcm(channels=2))
        self.invalid(*opts)
        wav.unlink()
        self.invalid(*opts)

    def test_voice_profile_rejects_linked_reference(self):
        self.create(*self.ref)
        wav = self.profile / "reference.wav"
        wav.unlink()
        try:
            wav.symlink_to(self.path)
        except OSError:
            self.skipTest("Symbolic links require permission on this system.")
        self.invalid("안녕.", "--profile", str(self.profile))

    def test_limits_and_whitespace(self):
        text = "[laughs]\n\t" + "가" * 290
        self.assertEqual(len(text), 300)
        for seed, takes in [(0, 1), (2**31 - 1, 10)]:
            params, uploads, deps = self.check(
                text, "--direction", "a" * 500, "--voice", "male",
                "--seed", str(seed), "--takes", str(takes),
            )
            self.assertEqual((params["text"], params["seed"], params["takes"]), (text, seed, takes))
            self.assertNotIn("reference", params)
            self.assertNotIn("reference_text", params)
            self.assertEqual((uploads, deps), ({}, {}))
        self.check("가", *self.ref[:-1], "나" * 300)
        self.check("[laughs] Wait. [pause:0.5s] Go!", "--language", "en")

    def test_invalid_arguments_never_connect(self):
        for args in [
            [], [""], [" \t\n"], ["[laughs] [pause:0.5s]"], ["가" * 301],
            ["x\x00y"], ["x\x7fy"], ["x\x85y"], ["x", "--direction", "a\x1bb"],
            ["[speaker:1] x"], ["x [ BackChannel:1]"], ["x<|audio|>"],
            ["[Speaker1] x"], ["[SPEAKER_2] y"], ["[backchannel_1] z"],
            ["x", "--direction", "[speaker] now"], ["x", *self.ref[:-1], "a <|tag|>"],
            ["x", "--direction", "a" * 501], ["x", "--takes", "0"], ["x", "--takes", "11"],
            ["x", "--takes", "1.5"], ["x", "--seed", "-1"], ["x", "--seed", str(2**31)],
            ["x", "--voice", "other"], ["x", "--language", "fr"], ["x", *self.ref[:2]],
            ["x", *self.ref[2:]], ["x", "--reference", "", *self.ref[2:]],
            ["x", "--reference", str(self.path.with_suffix(".mp3")), *self.ref[2:]],
            ["x", "--reference", str(self.path.with_name("missing.wav")), *self.ref[2:]],
            *[["x", *self.ref[:-1], value] for value in ("", " ", "[laughs]", "x\x0b", "가" * 301)],
        ]:
            with self.subTest(args=args):
                self.invalid(*args)

    def test_pcm_bounds_metadata_and_extensible(self):
        raw = pcm()
        # PCM subtype in a WAVEFORMATEXTENSIBLE fmt chunk.
        ext = struct.pack("<HHI", 22, 16, 4) + bytes.fromhex("0100000000001000800000aa00389b71")
        extended = raw[:16] + struct.pack("<IH", 40, 0xFFFE) + raw[22:36] + ext + raw[36:]
        for clip in (
            raw, pcm(width=3, rate=44100), pcm(channels=2, width=4, rate=48000, frames=15 * 48000),
            raw[:36] + b"JUNK\x03\0\0\0abc\0" + raw[36:], extended,
        ):
            self.path.write_bytes(clip[:4] + struct.pack("<I", len(clip) - 8) + clip[8:])
            self.assertEqual(self.check("안녕", *self.ref)[1], {"reference": self.path.read_bytes()})

    def test_acting_cues_require_spoken_words(self):
        for bad in ("Oops[", "Oops]", "No[[way]]!", "Hi []", "[ ] Hi", "…", "\u200b", "[laughs] !!!"):
            with self.subTest(text=bad):
                self.invalid(bad)
                self.invalid("Hi!", *self.ref[:-1], bad)
        for text, expected in [
            ("Stop[shouts]right there!", "Stop right there!"),
            ("[shouts] Stop [breathes] [shouts] right there!", "Stop right there!"),
            ("오지[shouts]마[gasps]!", "오지 마!"),
            ("Wait, [whispers]listen.", "Wait, listen."),
            ("Wait!\n[whispers]  Listen.", "Wait! Listen."),
            ('"[whispers] 조용히 따라와. [sigh]"', '"조용히 따라와."'),
            ("“ [whispers] 조용히 따라와 [sigh] ”", "“조용히 따라와”"),
            ("( [pause] Hello [sigh] )", "(Hello)"),
            ('"Wait!" [sigh] "Stay here."', '"Wait!" "Stay here."'),
            ('She said, "[whispers] Wait [pause]" and left.', 'She said, "Wait" and left.'),
        ]:
            self.assertEqual(spoken_words(text), expected)
            self.assertEqual(self.check(text)[0]["text"], text)

    def test_cues_before_elisions_and_closing_quotes(self):
        for word in ("’til", "’em", "’90s", "'til"):
            self.assertEqual(spoken_words("Wait [pause] " + word), "Wait " + word)
        self.assertEqual(spoken_words("‘Hi [sigh]’, ok"), "‘Hi’, ok")
        self.assertEqual(spoken_words("‘안녕 [sigh]’이라고"), "‘안녕’이라고")

    def test_short_for_text_mixed_scripts_and_isolated_edges(self):
        def tone(ms, level=1500):
            return struct.pack("<hh", level, -level) * (8 * ms)

        def warnings(samples, line="엄마, 나 오늘 혼자 자전거 탔어!"):
            return take_quality(samples, 16000, line)["warnings"]

        self.assertIn("short_for_text", warnings(tone(40), "Wait right there, 잠깐만!"))
        self.assertNotIn("short_for_text", warnings(tone(200), "아, OK!"))
        self.assertNotIn("short_for_text", warnings(tone(200), "오랜만이야!"))
        self.assertNotIn("short_for_text", warnings(tone(200), "Stay right there!"))
        pause, noise = bytes(16000 * 2 * 16 // 10), tone(20, 180)
        self.assertIn("short_for_text", warnings(tone(200) + pause + noise))
        self.assertIn("short_for_text", warnings(noise + pause + tone(200)))
        self.assertIn("short_for_text", warnings(tone(210) + pause + noise))
        self.assertNotIn("short_for_text", warnings(tone(240, 400) + pause + tone(140, 180)))
        self.assertNotIn("short_for_text", warnings(tone(900, 400)))

    def test_gateway_and_client_share_quality_checks(self):
        root = GRAPHS.parents[1]
        patch_text = (root / "docs/speech.patch").read_text(encoding="utf8")
        addition = patch_text.split("+++ b/speech_quality.py\n", 1)[1].split("\n--- ", 1)[0]
        source = "\n".join(line[1:] for line in addition.splitlines() if line.startswith("+")) + "\n"
        self.assertEqual(source, (root / "comfy_bridge/speech_quality.py").read_text(encoding="utf8"))

    def test_silent_and_cancelled_references_fail_offline(self):
        for width in (2, 3, 4):
            sample = (10 << (8*width - 8)).to_bytes(width, "little", signed=True)
            inverse = (-(10 << (8*width - 8))).to_bytes(width, "little", signed=True)
            for channels, data in [
                (1, bytes(width * 16000)), (1, sample * 16000),
                (1, sample + bytes(width * 15999)),
                (2, (sample + inverse + inverse + sample) * 8000),
            ]:
                with self.subTest(width=width, channels=channels):
                    self.path.write_bytes(pcm(width=width, channels=channels)[:44] + data)
                    self.invalid("Hi!", *self.ref)
                    self.create(*self.ref, expected=2)
                    self.assertFalse(self.profile.exists())

    def test_invalid_wavs_never_connect(self):
        raw = pcm()
        for label, data in {
            "empty": b"", "short": b"RIFF", "wrong type": b"OggS" + raw[4:],
            "truncated": raw[:-2], "truncated data chunk": raw[:40] + struct.pack("<I", 64000) + raw[44:],
            "float": raw[:20] + b"\x03\x00" + raw[22:], "8 bit": pcm(width=1),
            "12 bit": raw[:34] + b"\x0c\x00" + raw[36:], "surround": pcm(channels=3),
            "low rate": pcm(rate=15999), "high rate": pcm(rate=48001),
            "too short": pcm(frames=15999), "too long": pcm(frames=15 * 16000 + 1),
            "bad block size": raw[:32] + b"\x00\x00" + raw[34:],
            "too large": raw + bytes(8 * 1024**2),
        }.items():
            with self.subTest(case=label):
                self.path.write_bytes(data)
                self.invalid("안녕", *self.ref)
