"""Offline checks for the portable server, its model inventory and staging boundary."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from server import models, rebuild

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "server/runtime"


class ServerGuideTests(unittest.TestCase):
    def test_inventory(self):
        rows = list(models.rows(["all"]))
        self.assertEqual((len(rows), sum(r[2] for g, r in rows)), (104, 133243570587))
        self.assertEqual(len({r[1] for g, r in rows}), len(rows))
        for group, (src, dest, size, sha) in rows:
            self.assertEqual(len({"repository", "github", "zip"} & set(group)), 1)
            if "zip" not in group:
                self.assertRegex(group["revision"], "^[0-9a-f]{40}$")
            for name in (src, dest):
                self.assertNotIn("..", Path(name).parts)
                self.assertFalse(Path(name).is_absolute())
            self.assertTrue(dest.startswith(("weights/", "vendor/mv-adapter/models/")))
            self.assertGreater(size, 0)
            self.assertRegex(sha, "^[0-9a-f]{64}$")
        self.assertEqual(len(list(models.rows(["speech"]))), 4)
        self.assertEqual(len(list(models.rows(["pixal"]))), 6)
        self.assertEqual(len(list(models.rows(["trellis"]))), 11)
        with self.assertRaises(ValueError):
            list(models.rows(["unknown"]))

    def test_worker_pins_match_model_inventory(self):
        rows = {r[1]: (g, r[3]) for g, r in models.rows(["all"])}
        kim = json.loads((RUNTIME / "deploy/kimodo-source.json").read_text())
        group, sha = rows["weights/kimodo/motion/model.safetensors"]
        self.assertEqual(group["repository"], "nvidia/Kimodo-SOMA-RP-v1.2")
        self.assertEqual(group["revision"], kim["models"]["motion"]["revision"])
        self.assertEqual(sha, kim["files"][0]["sha256"])
        for line in (RUNTIME / "vendor/zonos3-small/weights.sha256").read_text().splitlines():
            sha, name = line.split()
            self.assertEqual(sha, rows["weights/zonos3-small/" + name][1])
        for dest, (group, _) in rows.items():
            if group["profile"] == "motionbricks":
                self.assertEqual(group["github"], "NVlabs/MotionBricks")
                self.assertIn(group["revision"], dest)
        self.assertEqual(rebuild.SOURCES["source/audio"][1],
                         (RUNTIME / "vendor/zonos3-small/revision.txt").read_text().strip())
        for repo, revision in rebuild.SOURCES.values():
            self.assertRegex(repo, r"^[\w.-]+/[\w.-]+$")
            self.assertRegex(revision, "^[0-9a-f]{40}$")

    def test_download_integrity_and_no_replace(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            row = ("unit", "weights/sample", 3, hashlib.sha256(b"abc").hexdigest())
            dst = root / row[1]
            for payload in (b"bad", b"abc"):
                with patch.object(models, "download", lambda g, n, f, c: f.write(payload)):
                    if payload == b"bad":
                        with self.assertRaises(ValueError):
                            models.install(root, {}, row, root / "scratch")
                        self.assertFalse(dst.exists())
                    else:
                        models.install(root, {}, row, root / "scratch")
            with self.assertRaises(FileExistsError):
                models.install(root, {}, row, root / "scratch")
            self.assertIsNone(models.check(dst, *row[2:]))
            dst.write_bytes(b"zzz")
            self.assertEqual(models.check(dst, *row[2:]), "sha256")
            self.assertIsNone(models.check(dst, *row[2:], fast=True))

    def test_reference_runtime_is_portable(self):
        for p in RUNTIME.rglob("*.py"):
            code = p.read_text(encoding="utf-8")
            compile(code, str(p), "exec")
            self.assertNotRegex(code, r"/home/|/srv/|GPU-[a-fA-F0-9]{8}-")
        self.assertNotIn("bridge_grant", (RUNTIME / "poolctl.py").read_text(encoding="utf-8"))
        self.assertEqual((ROOT / "comfy_bridge/speech_quality.py").read_text(encoding="utf-8"),
                         (RUNTIME / "speech_quality.py").read_text(encoding="utf-8"))
        self.assertIn('HOST = "127.0.0.1"', (RUNTIME / "gateway.py").read_text(encoding="utf-8"))
        self.assertIn("WorkingDirectory=@ROOT@", (RUNTIME / "comfy-3d.service").read_text())

    def test_ui_notes_match_widgets(self):
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / "workflows.py"
            script.write_bytes((RUNTIME / script.name).read_bytes())
            subprocess.run([sys.executable, "-B", script], check=True)
            ui = script.parent / "runs/user/default/workflows/Comfy3D"
            for number, name, expected in (
                ("02", "kimodo", [3.0, 30, 42, "", "", -1, -1.0, -1, -1]),
                ("09", "transition", ["", "motionbricks", -1, 0, "align", 0.0, "", 42, ""]),
            ):
                graph = json.loads(next(ui.glob(number + "*.json")).read_text())
                worker, note = graph["nodes"]
                self.assertEqual(worker["type"], "Comfy3D_" + name)
                self.assertEqual(worker["widgets_values"][1:], expected)
                self.assertIn("Kimodo 1.2", note["widgets_values"][0])

    def test_new_stage_cannot_replace_existing_installation(self):
        if sys.platform != "linux":
            with tempfile.TemporaryDirectory() as folder:
                before = list(Path(folder).iterdir())
                result = subprocess.run(
                    [sys.executable, "-B", ROOT / "server/rebuild.py", "stage", "--root", Path(folder) / "stage"],
                    text=True, capture_output=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Ubuntu GPU host", result.stderr)
                self.assertEqual(before, list(Path(folder).iterdir()))
            return
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "stage"
            rebuild.stage(root)
            rebuild.ensure_stage(root)
            with self.assertRaises(FileExistsError):
                rebuild.stage(root)
            with self.assertRaises(ValueError):
                rebuild.configure(root, [])
            ui = root / "runs/user/default/workflows/Comfy3D"
            self.assertEqual(len(list(ui.glob("*.json"))), 9)
            self.assertEqual(len(list((root / "workflows").glob("*.json"))), 13)
            self.assertTrue((root / "modules/rig/helper.py").is_file())
            self.assertTrue((root / "modules/parts/local_parts_inference_worker.py").is_file())
            self.assertFalse((root / ".private/resources.json").exists())
            self.assertIn(str(root), (root / "comfy-3d.service").read_text())

    def test_runbook_local_links(self):
        for name in ("README.md", "AGENTS.md", "server/README.md", "docs/rebuild.ko.md",
                     "docs/kimodo.ko.md", "docs/protocol.md"):
            file = ROOT / name
            for target in re.findall(r"\]\(([^) ]+)\)", file.read_text(encoding="utf-8")):
                if "://" in target:
                    continue
                path, _, fragment = target.partition("#")
                follow = file.parent / path if path else file
                self.assertTrue(follow.exists(), f"{name} -> {target}")
                if fragment:
                    content = follow.read_text(encoding="utf-8")
                    anchors = set(re.findall(r'<a id="([^"]+)">', content))
                    headings = re.findall(r"^#+ (.*)$", content, re.M)
                    anchors.update(re.sub(r"[^\w -]", "", h.lower()).replace(" ", "-") for h in headings)
                    self.assertIn(fragment, anchors, f"{name} -> {target}")
