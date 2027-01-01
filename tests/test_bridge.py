"""Offline acceptance tests. The fake worker binds to loopback and never runs a model."""

import contextlib
import hashlib
import io
import json
import os
import shlex
import socket
import subprocess
import tempfile
import threading
import unittest
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from comfy_bridge import BridgeError
from comfy_bridge.__main__ import main, parser
from comfy_bridge.artifacts import fetch, manifest
from comfy_bridge.config import Settings, settings
from comfy_bridge.transport import Client, tunnel
from comfy_bridge.workflows import TASKS

RID = "a" * 32
CONTENT = b"test artifact"
HEALTH = {"service": "Comfy3D", "backend": False, "idle_seconds": 30}
ROOT = Path(__file__).resolve().parents[1]


def receipt():
    return {
        "id": RID,
        "task": "kimodo",
        "status": "completed",
        "files": [
            {
                "filename": "test.bin",
                "type": "output",
                "subfolder": "comfy3d/" + RID,
                "sha256": hashlib.sha256(CONTENT).hexdigest(),
                "bytes": len(CONTENT),
            }
        ],
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, value, status=200):
        if not isinstance(value, bytes):
            value = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(value)))
        self.end_headers()
        self.wfile.write(value)

    def record(self):
        path = urlsplit(self.path).path.removeprefix("/api/")
        self.server.calls.append(
            (self.command, path, self.headers.get("X-Comfy3D-Wake"))
        )
        return path

    def do_GET(self):
        s = self.server
        path = self.record()
        if path == "comfy3d/health":
            self.reply(s.health)
        elif path == "comfy3d/jobs/" + RID and s.job is not None:
            self.reply(s.job)
        elif path == "view":
            self.reply(s.artifact)
        elif path == "system_stats":
            if s.busy:
                self.reply(b"selected GPU busy", 503)
            else:
                self.reply({})
        elif path.startswith("object_info/"):
            self.reply({path.split("/")[-1]: s.node_info})
        else:
            self.reply({}, 404)

    def do_POST(self):
        s = self.server
        path = self.record()
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if path == "upload/image":
            s.upload = body
            name = body.split(b'filename="')[1].split(b'"')[0].decode()
            s.uploads[name] = body.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n--", 1)[0]
            self.reply({"name": name})
        elif path == "prompt":
            s.prompt = json.loads(body)["prompt"]
            s.job = receipt()
            if s.disconnect:
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
            else:
                self.reply({"prompt_id": "example-id"})
        else:
            self.reply({}, 400)


class BridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join()
        cls.server.server_close()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(
            os.environ,
            {
                "APPDATA": tmp.name,
                "LOCALAPPDATA": tmp.name,
                "XDG_STATE_HOME": tmp.name,
                "XDG_CONFIG_HOME": tmp.name,
            },
        )
        env.start()
        self.addCleanup(env.stop)
        for key in list(os.environ):
            if key.startswith("COMFY_BRIDGE_"):
                del os.environ[key]
        s = self.server
        s.node_info = {}
        s.uploads = {}
        s.calls, s.job, s.artifact, s.health, s.busy, s.disconnect = (
            [],
            None,
            CONTENT,
            HEALTH,
            False,
            False,
        )
        self.direct = ["--transport", "direct", "--port", str(s.server_port)]
        self.client = Client(s.server_port)

    def invoke(self, *args, expected=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(list(args))
        data = json.loads(out.getvalue())
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        self.assertEqual(code, expected, data)
        self.assertEqual(data["ok"], code == 0)
        self.assertEqual(data["schema_version"], 1)
        return data

    def call(self, *args, expected=0):
        return self.invoke(*self.direct, *args, "--json", expected=expected)

    def motion_source(self, frames=90, fps=30):
        r = self.server.job = receipt()
        r["files"][0]["filename"] = "motion.npz"
        r["info"] = {"frames": frames, "fps": fps}
        self.server.node_info = {"input": {"optional": {
            "reference": ["STRING"], "reference_frame": ["INT"], "at": ["FLOAT"],
            "prepare": ["INT"], "recover": ["INT"],
        }}}
        return r

    def test_kimodo_text_and_pose_graphs(self):
        self.call("kimodo", "walk", "--submit-only")
        self.assertEqual(set(self.server.prompt["1"]["inputs"]), {"prompt", "request_id", "steps", "seed", "seconds"})
        sample = json.loads((ROOT / "workflows/3d/kimodo-pose.json").read_text())["1"]["inputs"]
        self.motion_source()
        self.call("kimodo", sample["prompt"], "--reference", RID, "--reference-frame", "49",
                  "--at", "1.9", "--prepare", "0", "--recover", "89", "--submit-only")
        actual = self.server.prompt["1"]["inputs"]
        self.assertEqual(actual, dict(sample, reference=RID, request_id=actual["request_id"]))
        self.assertFalse(self.server.uploads)

    def test_kimodo_clip_and_zero_time_pose(self):
        for task, extra in (("gemx", []), ("transition", ["--reference-frame", "0", "--at", "0"])):
            self.motion_source(fps=24)["task"] = task
            self.call("kimodo", "walk", "--reference", RID, *extra, "--submit-only")
            graph = self.server.prompt["1"]["inputs"]
            self.assertEqual(graph["reference"], RID)
            self.assertEqual(graph.get("at"), 0 if extra else None)
            self.assertNotIn("prepare", graph)

    def test_kimodo_invalid_pose_stops_offline(self):
        ref = ["--reference", RID]
        pose = [*ref, "--reference-frame", "49"]
        for extra in (["--reference", "file.npz"], ["--at", "1"], ["--reference-frame", "4"],
                      [*ref, "--recover", "2"], [*ref, "--at", "0"], pose,
                      [*pose, "--at", "nan"], [*pose, "--at", "2.999"], [*pose, "--at", "3"],
                      [*pose, "--at", "0.2", "--prepare", "0"], [*pose, "--at", "2.7", "--recover", "0"]):
            with self.subTest(extra=extra):
                self.call("kimodo", "kick", *extra, expected=2)
        self.assertFalse(self.server.calls)

    def test_kimodo_bad_reference_stops_before_wake(self):
        for field in ("--prepare", "--recover", "--reference-frame"):
            self.motion_source(60)
            extra = [] if field == "--reference-frame" else ["--reference-frame", "0"]
            data = self.call("kimodo", "kick", "--reference", RID, *extra, "--at", "1", field, "60", expected=2)
            self.assertEqual(data["error"]["code"], "INVALID_INPUT")
        for changes in ({"task": "speech"}, {"status": "running"}, {"files": []}, {"info": {"fps": 0, "frames": 5}}):
            self.motion_source().update(changes)
            data = self.call("kimodo", "walk", "--reference", RID, expected=2)
            self.assertEqual(data["error"]["code"], "INVALID_DEPENDENCY")
        self.assertTrue(all(m == "GET" and not wake and path in ("comfy3d/health", "comfy3d/jobs/" + RID)
                            for m, path, wake in self.server.calls))

    def test_kimodo_no_silent_fallback(self):
        self.motion_source()
        del self.server.node_info["input"]["optional"]["at"]
        data = self.call("kimodo", "kick", "--reference", RID, "--reference-frame", "9", "--at", "1", expected=3)
        self.assertEqual(data["error"]["code"], "NODE_INCOMPATIBLE")
        self.assertFalse(any(m == "POST" for m, _, _ in self.server.calls))

    def test_offline_catalog(self):
        data = self.invoke("--json", "capabilities")["data"]
        self.assertEqual(set(data["tasks"]), set(TASKS))
        self.assertFalse(data["live_checked"])
        self.assertEqual(self.server.calls, [])
        for task, spec in TASKS.items():
            graph = json.loads(
                (ROOT / "workflows" / "3d" / (task + ".json")).read_text(encoding="utf-8")
            )["1"]
            self.assertEqual(graph["class_type"], "Comfy3D_" + task)
            # The example graphs use the resolved high preset with no size limit.
            # Optional references, size limits and GeoSAM2 prompts are omitted by default.
            omitted = {
                "segment": {"view", "parts"},
                "speech": {"reference", "reference_text", "profile"},
                "kimodo": {"reference", "reference_frame", "at", "prepare", "recover"},
            }.get(task, {"max_size_mb"})
            expected = {
                "file" if key == "source" else key
                for key in spec["inputs"]
                if key not in omitted
            }
            self.assertEqual(set(graph["inputs"]), expected | {"request_id"})
            for key, item in spec["inputs"].items():
                if key in omitted:
                    if task != "segment":
                        self.assertIsNone(item["default"])
                    continue
                if (
                    "default" in item
                    and task == "multiview"
                    and key in ("left", "back", "right")
                ):
                    self.assertEqual(graph["inputs"][key], key + ".png")
                elif key == "texture_tilt":
                    self.assertEqual(item["default"], "auto")
                    self.assertEqual(graph["inputs"][key], 0)  # No UltraTex pass in auto mode.
                elif "default" in item:
                    self.assertEqual(graph["inputs"][key], item["default"])

    def test_config_precedence_with_flags_after_command(self):
        config = self.root / "example.toml"
        config.write_text(
            '[connection]\ntransport="ssh"\nhost="test-alias"\nport=1000\n'
        )
        os.environ["COMFY_BRIDGE_CONFIG"] = str(config)
        os.environ["COMFY_BRIDGE_PORT"] = "2000"
        info = self.invoke("config")["data"]
        self.assertEqual(info["port"], 2000)
        self.assertEqual(info["sources"]["host"], "config")
        self.assertNotIn("test-alias", json.dumps(info))
        self.assertEqual(
            self.invoke("doctor", *self.direct)["data"]["transport"], "direct"
        )

    def test_invalid_settings_never_dial(self):
        self.assertEqual(
            self.invoke("doctor", expected=2)["error"]["code"], "CONFIG_MISSING"
        )
        with self.assertRaises(BridgeError):
            settings(
                parser().parse_args(["doctor", "--transport", "ssh", "--host=-bad"])
            )
        self.invoke("doctor", "--config", "relative.toml", expected=2)
        self.invoke("doctor", "--host", "test-alias", *self.direct, expected=2)
        self.assertFalse(self.server.calls)

    def test_bad_inputs_never_dial(self):
        for args in (
            ["status", "../"],
            ["kimodo", "x", "--seconds", "nan"],
            ["trellis", "does-not-exist.png"],
            ["rig", RID, "--beams", "12"],
            ["kimodo", "x", "--seed", "-1"],
            ["fetch", RID, "--timeout", "-1"],
            ["segment", RID, "--parts", str(self.root / "missing.json")],
            ["kimodo", "x", "--request-id", "hello"],
        ):
            result = self.call(*args, expected=2)
            if args[0] in TASKS:
                self.assertEqual(result["data"], {"submitted": False})
            else:
                self.assertIsNone(result["data"])
        self.assertFalse(self.server.calls)

    def test_failure_before_prompt_reports_no_submission(self):
        self.enable_presets()
        request = ["kimodo", "walk", "--request-id", RID]
        self.assertEqual(self.invoke(*request, expected=2)["data"], {"submitted": False})
        for method, cause, code in (
            ("health", BridgeError("CONNECTION_FAILED", "offline", exit_code=3), 3),
            ("prepare", KeyboardInterrupt(), 130),
            ("upload", BridgeError("CONNECTION_FAILED", "upload interrupted", exit_code=3), 3),
        ):
            with self.subTest(method=method), patch.object(Client, method, side_effect=cause) as call:
                cmd = self.mesh_commands()[0] if method == "upload" else request
                self.assertEqual(self.call(*cmd, expected=code)["data"], {"submitted": False})
                call.assert_called_once()
        with patch("comfy_bridge.jobs.record", side_effect=OSError):
            self.assertEqual(self.call(*request, expected=5)["data"], {"submitted": False})
        self.assertFalse(any(path == "prompt" for _, path, _ in self.server.calls))
        self.assertEqual(self.invoke("recent")["data"]["attempts"], [])

    def test_unknown_prompt_error_keeps_recovery_id(self):
        for cause in (KeyboardInterrupt(), OSError(), ValueError(), TypeError()):
            with self.subTest(cause=cause), patch.object(Client, "submit", side_effect=cause) as post:
                failure = self.call("kimodo", "walk", "--request-id", RID, expected=4)
                post.assert_called_once()
                self.assertEqual(failure["data"], {"id": RID})
                self.assertEqual(failure["error"]["code"], "SUBMISSION_UNKNOWN")
                self.assertFalse(failure["error"]["retryable"])

    def test_gateway_mismatch_before_side_effects(self):
        self.server.health = {"service": "wrong", "backend": True, "idle_seconds": 30}
        error = self.call("kimodo", "walk", expected=3)["error"]
        self.assertEqual(error["code"], "GATEWAY_MISMATCH")
        self.assertEqual(self.server.calls, [("GET", "comfy3d/health", None)])

    def test_passive_lookup_download_and_cache(self):
        self.server.job = receipt()
        self.server.job["info"] = {
            "workflow_version": "fixture-v1",
            "options": {"quality": "low", "faces": 6000, "max_size_mb": 2.5, "texture": "auto"},
            "texture": {"requested": "auto", "applied": "native", "fallback_reason": "fixture"},
            "size_budget": {"max_bytes": 2500000, "final_bytes": len(CONTENT), "met": True},
            "warnings": ["Example warning"],
        }
        self.server.job["task"] = "trellis"
        self.call("doctor")
        self.call("status", RID)
        for _ in range(2):
            result = self.call("fetch", RID, "--out", str(self.root))
            self.assertEqual(result["data"]["info"], self.server.job["info"])
        self.assertTrue(all(header is None for _, _, header in self.server.calls))
        self.assertEqual(sum(path == "view" for _, path, _ in self.server.calls), 1)
        self.assertEqual((self.root / RID / "test.bin").read_bytes(), CONTENT)
        self.assertEqual(
            json.loads((self.root / RID / "receipt.json").read_bytes()), self.server.job
        )

    def test_job_id_and_no_duplicate_submission(self):
        args = [
            "kimodo",
            "walk",
            "--seconds",
            "2",
            "--request-id",
            RID,
            "--submit-only",
        ]
        result = self.call(*args)
        self.assertEqual(result["data"]["id"], RID)
        self.assertEqual(self.server.prompt["1"]["inputs"]["request_id"], RID)
        self.assertEqual(self.invoke("recent")["data"]["attempts"][0]["id"], RID)
        duplicate = self.call(*args, expected=4)
        self.assertEqual(duplicate["error"]["code"], "JOB_EXISTS")
        self.assertEqual(duplicate["data"], {"id": RID, "submitted": False})
        self.assertEqual(duplicate["error"]["next_command"], "comfy-bridge status " + RID)
        self.assertEqual(
            [path for _, path, wake in self.server.calls if wake], ["system_stats"]
        )
        self.assertEqual(sum(method == "POST" for method, _, _ in self.server.calls), 1)

    def test_duplicate_reported_by_prompt_keeps_recovery_id(self):
        with patch.object(
            Client, "submit", side_effect=BridgeError("JOB_EXISTS", "duplicate", exit_code=4)
        ) as post:
            failure = self.call("kimodo", "walk", "--request-id", RID, expected=4)
        post.assert_called_once()
        self.assertEqual(failure["data"], {"id": RID})
        self.assertEqual(failure["error"]["next_command"], "comfy-bridge status " + RID)

    def test_explicit_same_id_after_verified_missing(self):
        args = ["kimodo", "walk", "--request-id", RID, "--submit-only"]
        self.call(*args)
        self.server.job = None
        missing = self.call("status", RID, expected=4)
        self.assertIsNone(missing["error"]["next_command"])
        self.assertEqual(self.call(*args)["data"]["id"], RID)
        self.assertEqual(len(self.invoke("recent")["data"]["attempts"]), 1)

    def test_post_acceptance_error_is_not_a_retryable_submit(self):
        with patch(
            "comfy_bridge.jobs.wait",
            side_effect=BridgeError(
                "CONNECTION_FAILED",
                "broken",
                retry=True,
                exit_code=3,
                next_command="comfy-bridge doctor",
            ),
        ):
            failure = self.call("kimodo", "walk", "--request-id", RID, expected=3)
        self.assertEqual(failure["data"], {"id": RID, "submitted": True})
        self.assertFalse(failure["error"]["retryable"])
        self.assertEqual(failure["error"]["next_command"], "comfy-bridge fetch " + RID)
        self.assertEqual(sum(method == "POST" for method, _, _ in self.server.calls), 1)

    def test_post_acceptance_protocol_error_retains_id(self):
        with patch("comfy_bridge.jobs.wait", side_effect=ValueError):
            failure = self.call("kimodo", "walk", "--request-id", RID, expected=3)
        self.assertEqual(failure["data"], {"id": RID, "submitted": True})
        self.assertFalse(failure["error"]["retryable"])
        self.assertIn(RID, failure["error"]["next_command"])

    def test_passive_reconnect_and_limit(self):
        from comfy_bridge.jobs import wait
        from comfy_bridge.transport import unavailable

        with (
            patch.object(self.client, "lookup", side_effect=[unavailable(), receipt()]),
            patch.object(
                self.client, "reconnect", wraps=self.client.reconnect
            ) as restore,
            patch("comfy_bridge.jobs.time.sleep"),
        ):
            self.assertEqual(wait(self.client, RID, 30), receipt())
            restore.assert_called_once()
        with (
            patch.object(self.client, "lookup", side_effect=unavailable()) as lookup,
            patch("comfy_bridge.jobs.time.sleep"),
        ):
            with self.assertRaises(BridgeError):
                wait(self.client, RID, 30)
            self.assertEqual(lookup.call_count, 4)
        self.assertTrue(
            all(call == ("GET", "comfy3d/health", None) for call in self.server.calls)
        )

    def test_health_schema_and_finite_json(self):
        for idle in [None, 0, 1.5]:
            self.server.health = dict(HEALTH, idle_seconds=idle)
            self.assertEqual(self.call("doctor")["data"]["idle_seconds"], idle)
        for idle in [False, -1, float("nan"), float("inf")]:
            self.server.health = dict(HEALTH, idle_seconds=idle)
            self.assertEqual(
                self.call("doctor", expected=3)["error"]["code"], "GATEWAY_MISMATCH"
            )
        self.server.health = HEALTH
        self.server.job = dict(receipt(), progress=float("nan"))
        self.assertEqual(
            self.call("status", RID, expected=3)["error"]["code"], "PROTOCOL_ERROR"
        )

    def test_unusual_input_round_trip(self):
        prompt = '한 걸음 & "pause" | 100% %PATH%\\path\nThen turn.'
        self.call("kimodo", prompt, "--submit-only")
        self.assertEqual(self.server.prompt["1"]["inputs"]["prompt"], prompt)

    def test_lost_submission_response(self):
        self.server.disconnect = True
        result = self.call("kimodo", "walk", "--request-id", RID, expected=4)
        self.assertEqual(result["error"]["code"], "SUBMISSION_UNKNOWN")
        self.assertEqual(result["data"], {"id": RID})
        self.assertFalse(result["error"]["retryable"])
        self.assertIn(RID, result["error"]["next_command"])
        self.assertEqual(self.call("status", RID)["data"]["status"], "completed")

    def test_busy_stops_before_post(self):
        self.server.busy = True
        result = self.call("kimodo", "walk", expected=3)
        self.assertEqual(result["error"]["code"], "GPU_BUSY")
        self.assertEqual(result["data"], {"submitted": False})
        self.assertTrue(result["error"]["retryable"])
        self.assertTrue(all(method == "GET" for method, _, _ in self.server.calls))

    def test_timeout_hint_retains_output_folder_on_submit_and_fetch(self):
        folder = "./배역 O'Brien & $cost"
        with patch("comfy_bridge.jobs.lookup", return_value={"id": RID, "status": "running"}):
            for command in (("kimodo", "walk", "--request-id", RID), ("fetch", RID)):
                result = self.call(*command, "--out", folder, "--timeout", "0", expected=4)
                self.assertEqual(result["error"]["code"], "WAIT_TIMEOUT")
                hint = result["error"]["next_command"]
                if os.name == "nt":
                    self.assertEqual(hint, "comfy-bridge fetch " + RID + " --out './배역 O''Brien & $cost'")
                else:
                    self.assertEqual(shlex.split(hint), ["comfy-bridge", "fetch", RID, "--out", folder])
        self.assertEqual(sum(method == "POST" for method, _, _ in self.server.calls), 1)

    def test_prompt_5xx_passive_check_does_not_replay(self):
        # The ID can be reserved and failed by the gateway before it returns 503.
        failed = dict(receipt(), status="failed", error_message="No eligible GPU.")
        for record, expected in (
            (failed, "JOB_FAILED"),
            (None, "SUBMISSION_UNKNOWN"),
            (dict(failed, task="rig"), "SUBMISSION_UNKNOWN"),
            (dict(failed, id="b" * 32), "SUBMISSION_UNKNOWN"),
            (dict(failed, status="queued"), "SUBMISSION_UNKNOWN"),
        ):
            self.server.calls.clear()
            self.server.job = None

            def unavailable(handler):
                handler.record()
                handler.rfile.read(int(handler.headers["Content-Length"]))
                handler.server.job = record
                handler.reply(b"capacity exhausted", 503)

            with patch.object(Handler, "do_POST", unavailable):
                result = self.call("kimodo", "walk", "--request-id", RID, "--submit-only",
                                   "--gpu-wait", "600", expected=4)
            self.assertEqual(result["error"]["code"], expected)
            self.assertFalse(result["error"]["retryable"])
            self.assertEqual(result["error"]["next_command"], "comfy-bridge status " + RID)
            if expected == "JOB_FAILED":
                self.assertEqual(result["data"], {"id": RID, "submitted": True})
                self.assertEqual(result["error"]["message"], "No eligible GPU.")
            else:
                self.assertEqual(result["data"], {"id": RID})
            self.assertEqual(self.server.calls[-2:], [("POST", "prompt", None), ("GET", "comfy3d/jobs/" + RID, None)])
            self.assertEqual(sum(method == "POST" for method, _, _ in self.server.calls), 1)

    def test_voice_create_input_help_is_specific(self):
        result = self.invoke("voice", "create", "missing", "--reference", "none.wav", expected=2)
        self.assertEqual(result["error"]["next_command"], "comfy-bridge voice create --help")
        self.assertEqual(self.server.calls, [])

    def test_face_options_catalog_and_help(self):
        tasks = self.invoke("capabilities")["data"]["tasks"]
        mesh_fields = {
            "quality", "faces", "max_size_mb", "texture", "texture_blend", "texture_seam_correction",
            "texture_refs", "texture_views", "texture_tilt",
        }
        presets = {
            "preview": 6000, "low": 6000, "medium": 15000,
            "high": 30000, "max": 50000, "source": 300000,
        }
        for name, task in tasks.items():
            inputs = task["inputs"]
            if name not in ("trellis", "multiview"):
                self.assertTrue(mesh_fields.isdisjoint(inputs))
                continue
            for key in mesh_fields:
                self.assertEqual(inputs[key]["cli"], "--" + key.replace("_", "-"))
                self.assertFalse(inputs[key]["required"])
            self.assertEqual(inputs["quality"]["default"], "high")
            self.assertEqual(inputs["texture"]["default"], "auto")
            self.assertEqual(inputs["texture"]["choices"], ["auto", "mv-adapter", "ultratex", "native"])
            self.assertEqual(inputs["texture"]["aliases"], {"mvadapter": "mv-adapter"})
            self.assertEqual(inputs["texture"]["auto_default"], "mv-adapter")
            self.assertEqual(inputs["texture"]["auto_fallback"], "native")
            mv = task["constraints"]["mv-adapter"]
            self.assertEqual((mv["reference_view"], mv["views"], mv["view_size"]), ("front", 6, 1024))
            self.assertEqual((mv["reference_scale"], mv["seed"], mv["steps"], mv["cfg"]), (1.0, 1, 50, 3))
            self.assertEqual(mv["replaces"], ["base_color"])
            self.assertEqual(mv["preserves"], ["metallic_roughness"])
            self.assertIs(mv["seam_correction_default"], True)
            self.assertEqual(mv["blend_default"], "front")
            self.assertEqual(inputs["texture_blend"]["choices"], ["front", "legacy"])
            self.assertEqual(inputs["texture_blend"]["default"], "front")
            self.assertEqual(inputs["texture_blend"]["requires"], {"texture": ["auto", "mv-adapter"]})
            correction = inputs["texture_seam_correction"]
            self.assertEqual(correction["type"], "bool")
            self.assertIs(correction["default"], True)
            self.assertEqual(correction["negative_flag"], "--no-texture-seam-correction")
            self.assertEqual(correction["requires"], {"texture": ["auto", "mv-adapter"]})
            self.assertEqual(inputs["texture_refs"]["choices"], ["front", "all"])
            self.assertEqual(inputs["texture_views"]["choices"], [6, 10])
            tilt = inputs["texture_tilt"]
            self.assertEqual(tilt["default"], "auto")
            self.assertEqual((tilt["min"], tilt["max"], tilt["special_values"]), (0, 60, ["auto"]))
            constraints = task["constraints"]["ultratex"]
            self.assertEqual(constraints["projection_cameras"]["10"]["metallic_roughness"], 6)
            self.assertEqual(constraints["requires"], {"texture": "ultratex"})
            self.assertEqual(constraints["inputs"], ["texture_refs", "texture_views", "texture_tilt"])
            self.assertEqual(inputs["faces"]["default"], 30000)
            self.assertEqual(inputs["resolution"]["default"], 1024)
            self.assertIsNone(inputs["max_size_mb"]["default"])
            self.assertEqual(inputs["max_size_mb"]["type"], "float")
            self.assertEqual(inputs["max_size_mb"]["min"], 0.000001)
            self.assertEqual(inputs["max_size_mb"]["bytes_per_unit"], 1000000)
            self.assertEqual(inputs["quality"]["choices"], list(presets))
            self.assertEqual(inputs["quality"]["target_faces"], presets)
            self.assertNotIn("client_only", inputs["quality"])
            self.assertEqual(inputs["faces"]["type"], "int")
            self.assertEqual((inputs["faces"]["min"], inputs["faces"]["max"]), (1000, 300000))
            self.assertNotIn("mutually_exclusive", task["constraints"])
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as done:
                parser().parse_args([name, "--help"])
            self.assertEqual(done.exception.code, 0)
            help_text = " ".join(out.getvalue().split())
            for key, count in presets.items():
                self.assertIn(f"{key}={count}", help_text)
            self.assertIn("1000 to 300000", help_text)
            self.assertIn("--texture {auto,mv-adapter,ultratex,native}", help_text)
            self.assertIn("six 1024 px views", help_text)
            self.assertIn("--texture-blend {front,legacy}", help_text)
            self.assertIn("--texture-seam-correction", help_text)
            self.assertIn("--no-texture-seam-correction", help_text)
            self.assertIn("--texture-refs {front,all}", help_text)
            self.assertIn("--texture-views {6,10}", help_text)
            self.assertIn("--texture-tilt DEGREES|auto", help_text)
            self.assertIn("info.texture.applied", help_text)
            self.assertIn("--max-size-mb", help_text)
            self.assertIn("decimal MB", help_text)
            self.assertIn("selects high", help_text)
            self.assertIn("override individual preset values", help_text)
            self.assertIn("without --quality", help_text)
        defaults = "default_faces_by_resolution"
        self.assertEqual(
            tasks["trellis"]["constraints"][defaults],
            {"512": 30000, "1024": 30000, "1536": 30000},
        )
        engines = tasks["multiview"]["constraints"]["by_engine"]
        self.assertEqual(engines["trellis"][defaults], {"512": 30000, "1024": 30000})
        self.assertEqual(engines["pixal3d"][defaults], {"1024": 30000})
        self.assertEqual(engines["trellis"]["atlas_by_resolution"], {"512": 1024, "1024": 2048})
        self.assertEqual(engines["pixal3d"]["atlas_by_resolution"], {"1024": 2048})
        self.assertNotIn("atlas", tasks["multiview"]["inputs"])
        self.assertFalse(self.server.calls)

    def mesh_commands(self):
        front, back = self.root / "front.png", self.root / "back.png"
        front.write_bytes(b"front")
        back.write_bytes(b"back")
        return [
            ["trellis", str(front)],
            ["multiview", str(front), "--engine", "trellis", "--back", str(back)],
            ["multiview", str(front), "--engine", "pixal3d"],
            ["multiview", str(front), "--engine", "pixal3d", "--back", str(back)],
        ]

    def mesh_prompt(self, cmd, *flags):
        self.call(*cmd, *flags, "--submit-only")
        return self.server.prompt["1"]["inputs"]

    def enable_presets(self):
        fields = {
            "faces": ["INT", {"min": 1000, "max": 300000}],
            "quality": [["preview", "low", "medium", "high", "max", "source"], {"default": "high"}],
            "texture": [["auto", "mv-adapter", "ultratex", "native"], {"default": "auto"}],
            "texture_blend": [["front", "legacy"], {"default": "front"}],
            "texture_seam_correction": ["BOOLEAN", {"default": True}],
            "max_size_mb": ["FLOAT", {"min": 0, "max": 1000000}],
        }
        self.server.node_info = {"input": {"optional": fields}}

    def test_high_mesh_defaults_and_faces_only(self):
        self.enable_presets()
        for cmd, custom in zip(self.mesh_commands(), (1000, 23456, 300000, 7000)):
            with self.subTest(cmd=cmd):
                original = self.mesh_prompt(cmd)
                self.assertEqual(original["quality"], "high")
                self.assertEqual(original["texture"], "auto")
                self.assertEqual(original["texture_blend"], "front")
                self.assertIs(original["texture_seam_correction"], True)
                self.assertEqual(original["faces"], 30000)
                self.assertNotIn("max_size_mb", original)
                self.assertEqual(original["resolution"], 1024)
                self.assertEqual(original.get("atlas"), 1024 if cmd[0] == "trellis" else None)
                result = self.mesh_prompt(cmd, "--faces", str(custom))
                self.assertEqual(set(result), set(original))
                self.assertIs(type(result["faces"]), int)
                self.assertEqual(result["faces"], custom)
                for key in ("quality", "resolution", "atlas", "engine", "fov", "seed", "texture"):
                    self.assertEqual(result.get(key), original.get(key))

    def test_fine_detail_example_overrides_only_the_atlas(self):
        self.enable_presets()
        tasks = self.invoke("capabilities")["data"]["tasks"]
        example = tasks["trellis"]["examples"]["character_or_fine_detail"]
        self.assertIn("--quality high --atlas 2048", example)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            parser().parse_args(["trellis", "--help"])
        self.assertIn(example, out.getvalue().splitlines())
        single = self.mesh_commands()[0]
        default = self.mesh_prompt(single)
        self.assertEqual(default["atlas"], 1024)
        with contextlib.chdir(self.root):
            self.call(*example.split()[1:])
        prompted = self.server.prompt["1"]["inputs"]
        self.assertEqual(prompted["atlas"], 2048)
        for key in ("quality", "resolution", "faces", "texture", "seed"):
            self.assertEqual(prompted[key], default[key])

    def test_explicit_settings_without_preset(self):
        self.enable_presets()
        single, multi, _, _ = self.mesh_commands()
        result = self.mesh_prompt(single, "--resolution", "1536", "--atlas", "512")
        self.assertEqual((result["resolution"], result["atlas"]), (1536, 512))
        self.assertEqual((result["quality"], result["faces"]), ("high", 30000))
        result = self.mesh_prompt(multi, "--faces", "6000", "--resolution", "512")
        self.assertEqual((result["resolution"], result["faces"]), (512, 6000))
        self.assertEqual(result["quality"], "high")
        self.assertNotIn("atlas", result)

    def test_all_quality_presets_match_catalog_and_prompts(self):
        self.enable_presets()
        tasks = self.invoke("capabilities")["data"]["tasks"]
        for cmd in self.mesh_commands():
            constraints = tasks[cmd[0]]["constraints"]
            engine = None
            if cmd[0] == "multiview":
                engine = cmd[cmd.index("--engine") + 1]
                constraints = constraints["by_engine"][engine]
            for preset, faces, resolution, atlas in (
                ("preview", 6000, 512, 1024),
                ("low", 6000, 1024, 1024),
                ("medium", 15000, 1024, 1024),
                ("high", 30000, 1024, 1024),
                ("max", 50000, 1024, 2048),
                ("source", 300000, 1024, 4096),
            ):
                with self.subTest(cmd=cmd, quality=preset):
                    result = self.mesh_prompt(cmd, "--quality", preset)
                    expected = {"faces": faces, "resolution": resolution}
                    if cmd[0] == "trellis":
                        expected["atlas"] = atlas
                    else:
                        expected["resolution"] = 512 if engine == "trellis" and preset == "preview" else 1024
                        self.assertNotIn("atlas", result)
                        self.assertEqual(result["engine"], engine)
                    self.assertEqual(constraints["quality_defaults"][preset], expected)
                    self.assertEqual({k: result[k] for k in expected}, expected)
                    self.assertEqual(result["quality"], preset)
                    self.assertEqual(result["texture"], "auto")
                    self.assertEqual(result["seed"], 42)
                    self.assertNotIn("max_size_mb", result)

    def test_mesh_overrides_are_independent_and_order_insensitive(self):
        self.enable_presets()
        single, multi, pixal, pixal_multi = self.mesh_commands()
        for cmd, flags, expected in (
            (single, "--quality max --faces 8000", (8000, 1024, 2048)),
            (single, "--resolution 512 --quality source", (300000, 512, 4096)),
            (single, "--quality max --atlas 1024", (50000, 1024, 1024)),
            (single, "--faces 30000 --quality source", (30000, 1024, 4096)),
            (single, "--resolution 1024 --quality preview", (6000, 1024, 1024)),
            (single, "--faces 6000 --atlas 512 --quality high --resolution 1536", (6000, 1536, 512)),
            (single, "--quality low --faces 6000", (6000, 1024, 1024)),
            (multi, "--quality preview --resolution 1024", (6000, 1024, None)),
            (multi, "--faces 7999 --quality max --resolution 512", (7999, 512, None)),
            (pixal, "--quality low --faces 300000", (300000, 1024, None)),
            (pixal_multi, "--faces 1000 --quality max", (1000, 1024, None)),
        ):
            with self.subTest(cmd=cmd, flags=flags):
                opts = flags.split()
                result = self.mesh_prompt(cmd, *opts)
                self.assertEqual(result["quality"], opts[opts.index("--quality") + 1])
                self.assertEqual((result["faces"], result["resolution"], result.get("atlas")), expected)
                if cmd[0] == "multiview":
                    self.assertNotIn("atlas", result)

    def test_mesh_limits_still_apply_to_presets(self):
        single, multi, pixal, _ = self.mesh_commands()
        for cmd, flags in (
            (single, ["--atlas", "4095"]),
            (multi, ["--atlas", "2048"]),
            (multi, ["--resolution", "1536"]),
            (pixal, ["--resolution", "512"]),
        ):
            with self.subTest(cmd=cmd, flags=flags):
                result = self.call(*cmd, "--quality", "low", *flags, expected=2)
                self.assertEqual(result["data"], {"submitted": False})
        self.assertFalse(self.server.calls)

    def test_quality_schema_before_upload(self):
        cmd = [*self.mesh_commands()[0], "--quality", "low", "--submit-only"]
        for schema in (
            None, ["INT"], [["medium", "high"]], ["COMBO", {}],
            ["COMBO", {"options": "STRING"}],
        ):
            with self.subTest(schema=schema):
                self.server.calls.clear()
                fields = {"faces": ["INT"]}
                if schema is not None:
                    fields["quality"] = schema
                self.server.node_info = {"input": {"optional": fields}}
                failure = self.call(*cmd, expected=3)
                self.assertEqual(failure["error"]["code"], "NODE_INCOMPATIBLE")
                self.assertEqual(failure["error"]["field"], "quality")
                self.assertEqual(failure["data"], {"submitted": False})
                self.assertTrue(all(m == "GET" for m, _, _ in self.server.calls))
        for schema in (["STRING"], [["default", "low"]], ["COMBO", {"options": ["low"]}]):
            self.server.node_info = {
                "input": {"optional": {"faces": ["INT"], "texture": [["auto", "mv-adapter"]],
                                       "texture_seam_correction": ["BOOLEAN"], "texture_blend": [["front"]]},
                          "required": {"quality": schema}}
            }
            self.call(*cmd)
            self.assertEqual(self.server.prompt["1"]["inputs"]["quality"], "low")

    def test_texture_modes_are_independent_of_mesh_and_size_settings(self):
        self.enable_presets()
        for cmd in self.mesh_commands():
            for mode in ("auto", "mv-adapter", "mvadapter", "ultratex", "native"):
                with self.subTest(cmd=cmd, mode=mode):
                    result = self.mesh_prompt(
                        cmd, "--texture", mode, "--quality", "max", "--faces", "7900",
                        "--max-size-mb", "2.25", "--seed", "17",
                    )
                    self.assertEqual(result["texture"], "mv-adapter" if mode == "mvadapter" else mode)
                    if mode in ("native", "ultratex"):
                        self.assertNotIn("texture_blend", result)
                        self.assertNotIn("texture_seam_correction", result)
                    else:
                        self.assertEqual(result["texture_blend"], "front")
                        self.assertIs(result["texture_seam_correction"], True)
                    self.assertEqual((result["quality"], result["faces"]), ("max", 7900))
                    self.assertEqual((result["resolution"], result["seed"]), (1024, 17))
                    self.assertEqual(result.get("atlas"), 2048 if cmd[0] == "trellis" else None)
                    self.assertEqual(result["max_size_mb"], 2.25)

    def test_mv_blend_is_independent_of_seam_correction(self):
        self.enable_presets()
        for cmd in self.mesh_commands():
            for blend in ("front", "legacy"):
                with self.subTest(cmd=cmd, blend=blend):
                    result = self.mesh_prompt(cmd, "--texture-blend", blend)
                    self.assertEqual(result["texture_blend"], blend)
                    self.assertIs(result["texture_seam_correction"], True)
                    result = self.mesh_prompt(cmd, "--texture", "mv-adapter", "--texture-blend", blend,
                                              "--no-texture-seam-correction")
                    self.assertEqual(result["texture_blend"], blend)
                    self.assertIs(result["texture_seam_correction"], False)

    def test_non_mv_blend_is_rejected_locally(self):
        for cmd in self.mesh_commands():
            for blend in ("front", "legacy"):
                for mode in ("native", "ultratex"):
                    failure = self.call(*cmd, "--texture", mode, "--texture-blend", blend, expected=2)
                    self.assertEqual(failure["error"]["code"], "INVALID_INPUT")
                    self.assertEqual(failure["error"]["field"], "texture_blend")
                    self.assertEqual(failure["data"], {"submitted": False})
            self.call(*cmd, "--texture-blend", "unknown", expected=2)
        self.assertFalse(self.server.calls)

    def test_mv_blend_support_before_upload(self):
        self.enable_presets()
        fields = self.server.node_info["input"]["optional"]
        cmd = self.mesh_commands()[0]
        del fields["texture_blend"]
        for schema in (None, ["STRING"], [], ["COMBO", {"options": ["legacy"]}], [["legacy"]]):
            if schema is not None:
                fields["texture_blend"] = schema
            failure = self.call(*cmd, "--submit-only", expected=3)
            self.assertEqual(failure["error"]["code"], "NODE_INCOMPATIBLE")
            self.assertEqual(failure["error"]["field"], "texture_blend")
            self.assertEqual(failure["data"], {"submitted": False})
        self.assertTrue(all(method == "GET" for method, _, _ in self.server.calls))
        del fields["texture_blend"]
        for mode in ("native", "ultratex"):
            self.assertNotIn("texture_blend", self.mesh_prompt(cmd, "--texture", mode))
        fields["texture_blend"] = ["COMBO", {"options": ["legacy", "front"]}]
        self.assertEqual(self.mesh_prompt(cmd, "--texture-blend", "legacy")["texture_blend"], "legacy")

    def test_seam_correction_flags_send_booleans_only_for_mv_adapter(self):
        self.enable_ultratex()
        for cmd in self.mesh_commands():
            for mode in ((), ("--texture", "auto"), ("--texture", "mv-adapter"), ("--texture", "mvadapter")):
                for flag, enabled in (("--texture-seam-correction", True), ("--no-texture-seam-correction", False)):
                    with self.subTest(cmd=cmd, mode=mode, flag=flag):
                        prompt = self.mesh_prompt(cmd, flag, *mode, "--quality", "max", "--faces", "2048")
                        self.assertIs(prompt["texture_seam_correction"], enabled)
                        self.assertEqual((prompt["quality"], prompt["faces"], prompt["texture_tilt"]), ("max", 2048, 0))

    def test_seam_correction_rejects_other_modes_offline(self):
        for cmd in self.mesh_commands():
            for mode in ("native", "ultratex"):
                for flag in ("--texture-seam-correction", "--no-texture-seam-correction"):
                    with self.subTest(cmd=cmd, mode=mode, flag=flag):
                        failure = self.call(*cmd, "--texture", mode, flag, expected=2)
                        self.assertEqual(failure["error"]["code"], "INVALID_INPUT")
                        self.assertEqual(failure["error"]["field"], "texture_seam_correction")
                        self.assertIn(flag, failure["error"]["message"])
                        self.assertEqual(failure["data"], {"submitted": False})
        self.assertFalse(self.server.calls)

    def test_seam_correction_requires_boolean_support_before_upload(self):
        self.enable_presets()
        fields = self.server.node_info["input"]["optional"]
        del fields["texture_seam_correction"]
        cmd = self.mesh_commands()[0]
        for schema in (None, [], ["INT"], ["STRING"], [["true", "false"]], ["BOOLEAN", None]):
            if schema is not None:
                fields["texture_seam_correction"] = schema
            for flags in ((), ("--texture", "mv-adapter"), ("--no-texture-seam-correction",)):
                with self.subTest(schema=schema, flags=flags):
                    failure = self.call(*cmd, *flags, "--submit-only", expected=3)
                    self.assertEqual(failure["error"]["code"], "NODE_INCOMPATIBLE")
                    self.assertEqual(failure["error"]["field"], "texture_seam_correction")
                    self.assertEqual(failure["data"], {"submitted": False})
        self.assertTrue(all(method == "GET" for method, _, _ in self.server.calls))
        del fields["texture_seam_correction"]
        for mode in ("native", "ultratex"):
            self.assertNotIn("texture_seam_correction", self.mesh_prompt(cmd, "--texture", mode))
        self.server.node_info["input"]["required"] = {"texture_seam_correction": ["BOOLEAN", {"default": False}]}
        self.assertIs(self.mesh_prompt(cmd)["texture_seam_correction"], True)

    def test_mv_adapter_and_auto_never_delegate_to_legacy_workers(self):
        self.enable_presets()
        fields = self.server.node_info["input"]["optional"]
        for cmd in self.mesh_commands():
            for field in (None, ["STRING"], [["auto", "ultratex", "native"]],
                          ["COMBO", {"options": ["auto", "ultratex"]}]):
                if field is None:
                    fields.pop("texture", None)
                else:
                    fields["texture"] = field
                for flags in ((), ("--texture", "auto"), ("--texture", "mv-adapter"), ("--texture", "mvadapter")):
                    with self.subTest(cmd=cmd, field=field, flags=flags):
                        result = self.call(*cmd, *flags, "--submit-only", expected=3)
                        self.assertEqual(result["error"]["code"], "NODE_INCOMPATIBLE")
                        self.assertEqual(result["error"]["field"], "texture")
                        self.assertIn("MV-Adapter", result["error"]["message"])
                        self.assertEqual(result["data"], {"submitted": False})
        self.assertTrue(all(method == "GET" for method, _, _ in self.server.calls))
        fields["texture"] = ["COMBO", {"options": ["auto", "mv-adapter"]}]
        self.assertEqual(self.mesh_prompt(cmd)["texture"], "auto")
        self.assertEqual(self.mesh_prompt(cmd, "--texture", "mvadapter")["texture"], "mv-adapter")

    def test_texture_schema_before_upload(self):
        self.enable_presets()
        schema = self.server.node_info["input"]
        del schema["optional"]["texture"]
        cmd = self.mesh_commands()[0]
        for mode, field in (
            ("ultratex", None),
            ("native", None),
            ("auto", []),
            ("auto", [["native"]]),
            ("auto", [["mv-adapter"]]),
            ("ultratex", ["INT"]),
            ("native", ["COMBO", {"options": ["auto"]}]),
        ):
            with self.subTest(mode=mode, field=field):
                self.server.calls.clear()
                schema["required"] = {"texture": field} if field is not None else {}
                failure = self.call(*cmd, "--texture", mode, "--submit-only", expected=3)
                self.assertEqual(failure["error"]["code"], "NODE_INCOMPATIBLE")
                self.assertEqual(failure["error"]["field"], "texture")
                self.assertEqual(failure["data"], {"submitted": False})
                self.assertTrue(all(method == "GET" for method, _, _ in self.server.calls))
        for field in (["STRING"], ["COMBO", {"options": ["ultratex"]}]):
            schema["required"] = {"texture": field}
            self.assertEqual(self.mesh_prompt(cmd, "--texture", "ultratex")["texture"], "ultratex")

    def test_invalid_texture_modes_never_dial(self):
        for cmd in self.mesh_commands():
            failure = self.call(*cmd, "--texture", "off", expected=2)
            self.assertEqual(failure["error"]["code"], "USAGE")
            self.assertEqual(failure["data"], {"submitted": False})
        self.call("rig", RID, "--texture", "auto", expected=2)
        self.assertFalse(self.server.calls)

    def enable_ultratex(self):
        self.enable_presets()
        self.server.node_info["input"]["optional"].update({
            "texture_refs": [["front", "all"], {"default": "front"}],
            "texture_views": ["INT", {"min": 6, "max": 10, "default": 6}],
            "texture_tilt": ["INT", {"min": -1, "max": 60, "default": -1}],
        })

    def test_ultratex_projection_defaults_and_overrides(self):
        self.enable_ultratex()
        defaults = {"texture_refs": "front", "texture_views": 6, "texture_tilt": 0}
        for cmd in self.mesh_commands():
            prompt = self.mesh_prompt(cmd)
            self.assertEqual({k: prompt[k] for k in defaults}, defaults)
            self.assertEqual(self.mesh_prompt(cmd, "--texture", "mv-adapter")["texture_tilt"], 0)
            self.assertEqual(self.mesh_prompt(cmd, "--texture", "ultratex")["texture_tilt"], -1)
            self.assertEqual(self.mesh_prompt(cmd, "--texture", "native")["texture_tilt"], 0)
            for tilt, expected in (("auto", -1), ("0", 0), ("30", 30), ("60", 60)):
                with self.subTest(cmd=cmd, tilt=tilt):
                    result = self.mesh_prompt(
                        cmd, "--texture", "ultratex", "--texture-tilt", tilt, "--texture-refs", "all",
                        "--texture-views", "10", "--quality", "max", "--seed", "7",
                    )
                    self.assertEqual(result["texture"], "ultratex")
                    self.assertEqual(result["texture_refs"], "all")
                    self.assertIs(type(result["texture_views"]), int)
                    self.assertIs(type(result["texture_tilt"]), int)
                    self.assertEqual((result["texture_views"], result["texture_tilt"]), (10, expected))
                    self.assertEqual((result["quality"], result["seed"]), ("max", 7))

    def test_ultratex_examples_reuse_only_supplied_images(self):
        self.enable_ultratex()
        tasks = self.invoke("capabilities")["data"]["tasks"]
        for key, task, views, expected in (
            ("ultratex_auto_tilt", "trellis", ["front"], ("front", 6, -1)),
            ("trellis_front_back_ultratex", "multiview", ["front", "back"], ("all", 6, -1)),
            ("trellis_four_ultratex", "multiview", ["front", "left", "back", "right"], ("all", 10, -1)),
        ):
            with self.subTest(example=key), contextlib.chdir(self.root):
                self.server.uploads.clear()
                for view in views:
                    (self.root / (view + ".png")).write_bytes(view.encode())
                example = tasks[task]["examples"][key]
                self.call(*example.split()[1:])
                p = self.server.prompt["1"]["inputs"]
                self.assertEqual(p["texture"], "ultratex")
                self.assertEqual((p["texture_refs"], p["texture_views"], p["texture_tilt"]), expected)
                uploads = {p["file" if task == "trellis" else view]: view.encode() for view in views}
                self.assertEqual(self.server.uploads, uploads)

    def test_invalid_ultratex_settings_are_offline(self):
        for cmd in self.mesh_commands():
            for flags in (
                "--texture-views 7", "--texture-views 6.3", "--texture-refs back", "--texture-tilt -1",
                "--texture-tilt 61", "--texture-tilt 1.5", "--texture-tilt AUTO",
                "--texture native --texture-refs all", "--texture native --texture-views 10",
                "--texture-tilt auto --texture native", "--texture native --texture-tilt 30",
            ):
                with self.subTest(cmd=cmd, flags=flags):
                    result = self.call(*cmd, *flags.split(), expected=2)
                    self.assertEqual(result["data"], {"submitted": False})
                    if "native" in flags:
                        self.assertEqual(result["error"]["code"], "INVALID_INPUT")
                        self.assertIn("--texture ultratex", result["error"]["message"])
        self.assertFalse(self.server.calls)

    def test_ultratex_options_require_explicit_ultratex(self):
        for cmd in self.mesh_commands():
            for mode in ("", "--texture auto", "--texture mv-adapter", "--texture mvadapter", "--texture native"):
                for flags in ("--texture-tilt auto", "--texture-tilt 0", "--texture-refs front",
                              "--texture-views 6", "--texture-refs all", "--texture-views 10"):
                    with self.subTest(cmd=cmd, mode=mode, flags=flags):
                        result = self.call(*cmd, *flags.split(), *mode.split(), expected=2)
                        self.assertEqual(result["data"], {"submitted": False})
                        self.assertEqual(result["error"]["code"], "INVALID_INPUT")
                        self.assertIn("--texture ultratex", result["error"]["message"])
        self.assertFalse(self.server.calls)

    def test_omitted_tilt_negotiates_legacy_support(self):
        self.enable_presets()
        fields = self.server.node_info["input"]["optional"]
        cmd = [*self.mesh_commands()[0], "--texture", "ultratex"]
        for args in ((), ("--texture-tilt", "0")):
            self.assertNotIn("texture_tilt", self.mesh_prompt(cmd, *args))
        for low, expected in ((0, 0), (-1, -1)):
            fields["texture_tilt"] = ["INT", {"min": low, "max": 60, "default": 0}]
            self.assertEqual(self.mesh_prompt(cmd)["texture_tilt"], expected)
            self.assertEqual(self.mesh_prompt(cmd, "--texture-tilt", "0")["texture_tilt"], 0)

    def test_ultratex_legacy_and_partial_support_before_upload(self):
        cmd = self.mesh_commands()[1]
        self.enable_presets()
        result = self.mesh_prompt(cmd, "--texture", "native")
        self.assertTrue({"texture_refs", "texture_views", "texture_tilt"}.isdisjoint(result))
        cmd = [*cmd, "--texture", "ultratex"]
        for key, value, schema in (
            ("texture_refs", "all", None),
            ("texture_refs", "all", [["front"]]),
            ("texture_views", "10", None),
            ("texture_views", "10", ["INT", {"max": 6}]),
            ("texture_views", "10", ["STRING"]),
            ("texture_tilt", "auto", None),
            ("texture_tilt", "auto", ["INT"]),
            ("texture_tilt", "auto", ["INT", {"min": 0}]),
            ("texture_tilt", "30", ["INT", {"max": 29}]),
            ("texture_tilt", "0", []),
        ):
            with self.subTest(field=key, value=value, schema=schema):
                self.server.calls.clear()
                self.server.node_info["input"]["required"] = {key: schema} if schema is not None else {}
                result = self.call(*cmd, "--" + key.replace("_", "-"), value, "--submit-only", expected=3)
                self.assertEqual(result["error"]["code"], "NODE_INCOMPATIBLE")
                self.assertEqual(result["error"]["field"], key)
                self.assertEqual(result["data"], {"submitted": False})
                self.assertTrue(all(m == "GET" for m, _, _ in self.server.calls))
        for field in (["STRING"], ["COMBO", {"options": ["front", "all"]}]):
            self.server.node_info["input"]["required"] = {"texture_refs": field}
            self.assertEqual(self.mesh_prompt(cmd, "--texture-refs", "all")["texture_refs"], "all")

    def test_size_limit_only_sent_when_requested(self):
        self.enable_presets()
        for cmd in self.mesh_commands():
            for value in ("0.000001", "2.375", "9"):
                with self.subTest(cmd=cmd, value=value):
                    result = self.mesh_prompt(
                        cmd, "--max-size-mb", value, "--faces", "39000", "--quality", "source"
                    )
                    self.assertEqual(result["max_size_mb"], float(value))
                    self.assertIs(type(result["max_size_mb"]), float)
                    self.assertEqual((result["quality"], result["faces"]), ("source", 39000))
                    self.assertEqual(result["resolution"], 1024)
                    self.assertEqual(result.get("atlas"), 4096 if cmd[0] == "trellis" else None)
            no_preset = self.mesh_prompt(cmd, "--max-size-mb", "2.5")
            self.assertEqual((no_preset["quality"], no_preset["faces"]), ("high", 30000))
            self.assertEqual(no_preset["max_size_mb"], 2.5)

    def test_invalid_size_limits_never_dial(self):
        for cmd in self.mesh_commands():
            for value in ("0", "-1", "0.0000009", "nan", "inf", "-inf", "1e500", "2MB", ""):
                with self.subTest(cmd=cmd, value=value):
                    result = self.call(*cmd, "--max-size-mb=" + value, expected=2)
                    self.assertIn(result["error"]["code"], ("USAGE", "INVALID_INPUT"))
                    self.assertEqual(result["data"], {"submitted": False})
        self.assertFalse(self.server.calls)

    def test_unsupported_size_limit_stops_before_upload(self):
        self.enable_presets()
        fields = self.server.node_info["input"]["optional"]
        del fields["max_size_mb"]
        cmd = self.mesh_commands()[0]
        self.assertNotIn("max_size_mb", self.mesh_prompt(cmd))
        for schema in (None, ["INT"], ["FLOAT", {"max": 1}], ["FLOAT", {"min": 4}]):
            with self.subTest(schema=schema):
                if schema is not None:
                    fields["max_size_mb"] = schema
                self.server.calls.clear()
                result = self.call(*cmd, "--max-size-mb", "2.5", "--submit-only", expected=3)
                self.assertEqual(result["error"]["code"], "NODE_INCOMPATIBLE")
                self.assertEqual(result["error"]["field"], "max_size_mb")
                self.assertEqual(result["data"], {"submitted": False})
                self.assertTrue(all(method == "GET" for method, _, _ in self.server.calls))

    def test_invalid_face_target_never_dials(self):
        for cmd in self.mesh_commands():
            for flags in (
                ["--quality", "low", "--faces", "0"],
                ["--quality", "default"],
                ["--quality", "ultra"],
                ["--faces", "999"],
                ["--faces", "300001"],
                ["--faces", "6000.5"],
                ["--faces", "false"],
                ["--faces", "1e5"],
            ):
                with self.subTest(cmd=cmd, flags=flags):
                    result = self.call(*cmd, *flags, expected=2)
                    self.assertIn(result["error"]["code"], ("USAGE", "INVALID_INPUT"))
                    self.assertEqual(result["data"], {"submitted": False})
        self.assertFalse(self.server.calls)

    def test_unsupported_face_target_stops_before_upload(self):
        cmds = self.mesh_commands()
        for cmd, args, info in (
            (cmds[0], ["--quality", "high"], {}),
            (cmds[1], ["--faces", "8000"], {"input": {"optional": {}}}),
            (cmds[2], ["--quality", "max"], {"input": {"required": {"faces": ["STRING"]}}}),
            (cmds[3], ["--faces", "9000"], {"input": {"optional": {"faces": ["INT", {"max": 6000}]}}}),
        ):
            with self.subTest(cmd=cmd):
                self.server.calls.clear()
                self.server.node_info = info
                error = self.call(*cmd, *args, "--submit-only", expected=3)["error"]
                self.assertEqual(error["code"], "NODE_INCOMPATIBLE")
                self.assertEqual(error["field"], "faces")
                self.assertEqual([m for m, _, _ in self.server.calls], ["GET"] * 3)
        self.assertEqual(self.invoke("recent")["data"]["attempts"], [])

    def test_trellis_front_back_example_and_uploads(self):
        single = io.StringIO()
        with contextlib.redirect_stdout(single), self.assertRaises(SystemExit):
            parser().parse_args(["trellis", "--help"])
        self.assertIn("comfy-bridge multiview --help", " ".join(single.getvalue().split()))
        task = self.invoke("capabilities")["data"]["tasks"]["multiview"]
        self.assertEqual(task["inputs"]["engine"]["default"], "trellis")
        self.assertFalse(task["inputs"]["engine"]["required"])
        self.assertFalse(task["inputs"]["engine"]["positional"])
        self.assertTrue(task["inputs"]["front"]["required"])
        self.assertTrue(task["inputs"]["front"]["positional"])
        for side in ("left", "back", "right"):
            self.assertFalse(task["inputs"][side]["required"])
        limits = task["constraints"]
        self.assertEqual(limits["ultratex_reference_view"], "front")
        self.assertTrue(limits["distinct_view_files"])
        self.assertEqual(limits["camera_azimuth_degrees"], {"front": 0, "left": 90, "back": 180, "right": 270})
        engines = limits["by_engine"]
        self.assertEqual(engines["trellis"]["views"], [2, 3, 4])
        self.assertEqual(engines["trellis"]["at_least_one_of"], ["left", "back", "right"])
        self.assertEqual(engines["pixal3d"]["views"], [1, 2, 3, 4])
        example = task["examples"]["trellis_front_back"]
        self.assertNotIn("--engine", example)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            parser().parse_args(["multiview", "--help"])
        help_text = " ".join(out.getvalue().split())
        self.assertIn(example, out.getvalue().splitlines())
        self.assertIn(task["examples"]["trellis_four"], out.getvalue().splitlines())
        self.assertIn(task["examples"]["pixal3d_single"], out.getvalue().splitlines())
        self.assertIn(task["examples"]["pixal3d_front_back"], out.getvalue().splitlines())
        self.assertIn("Omit missing view flags", help_text)
        self.assertIn("UltraTex uses only the front image", help_text)
        self.enable_presets()
        (self.root / "front.png").write_bytes(b"front view")
        (self.root / "back.png").write_bytes(b"back view")
        with contextlib.chdir(self.root):
            self.call(*example.split()[1:])
        node = self.server.prompt["1"]
        self.assertEqual(node["class_type"], "Comfy3D_multiview")
        p = node["inputs"]
        self.assertEqual((p["engine"], p["texture"]), ("trellis", "auto"))
        self.assertEqual((p["left"], p["right"]), ("", ""))
        self.assertEqual(self.server.uploads, {p["front"]: b"front view", p["back"]: b"back view"})
        self.assertEqual([path for method, path, _ in self.server.calls if method == "POST"],
                         ["upload/image", "upload/image", "prompt"])

    def test_multiview_padding_catalog_and_help(self):
        limits = self.invoke("capabilities")["data"]["tasks"]["multiview"]["constraints"]
        self.assertFalse(limits["square_required_for_multiple_views"])
        self.assertEqual(limits["image_side_pixels"], [32, 4096])
        padding = limits["multiple_view_padding"]
        self.assertEqual(padding["performed_by"], "worker")
        self.assertEqual(padding["square_input"], "unchanged")
        self.assertFalse(padding["crop"] or padding["resize"])
        self.assertEqual(padding["transparent_fill"], "transparent")
        self.assertEqual(padding["opaque_by_engine"], {
            "trellis": "remove_background_then_pad_transparent",
            "pixal3d": "pad_black_if_background_black_else_reject",
        })
        self.assertTrue(padding["applies_to_ultratex_references"])
        self.assertEqual(padding["receipt"], "info.view_padding")
        self.assertEqual(padding["receipt_fields"]["padding"], ["left", "top", "right", "bottom"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            parser().parse_args(["multiview", "--help"])
        help_text = " ".join(out.getvalue().split())
        for guidance in ("without cropping or resizing", "removes opaque backgrounds first",
                         "Transparent images get transparent padding", "no --atlas flag",
                         "both engines use a 2048 atlas",
                         "For 2-4 Pixal3D views use transparent cutouts or a black background",
                         "With front alone Pixal3D accepts opaque rectangles", "info.view_padding",
                         "Older workers may require square images"):
            self.assertIn(guidance, help_text)

    def test_multiview_padding_receipt_and_worker_errors(self):
        job = receipt()
        job["task"] = "multiview"
        job["info"] = {"view_padding": {"back": {
            "original_size": [161, 256], "padded_size": [256, 256],
            "padding": [47, 0, 48, 0], "fill": "transparent",
        }}}
        self.server.job = job
        self.call("fetch", RID, "--out", str(self.root))
        saved = json.loads((self.root / RID / "receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["info"], job["info"])
        message = "Pixal3D back view requires transparency or a black background."
        self.server.job = {"id": RID, "task": "multiview", "status": "failed", "error_message": message}
        error = self.call("fetch", RID, "--timeout", "0", expected=4)["error"]
        self.assertEqual((error["code"], error["message"]), ("JOB_FAILED", message))
        self.assertFalse(error["retryable"])
        self.assertFalse(any(method == "POST" for method, _, _ in self.server.calls))

    def test_pixal_single_upload(self):
        self.enable_presets()
        a = self.root / "art.png"
        a.write_bytes(b"one")
        self.call("multiview", str(a), "--engine", "pixal3d", "--submit-only")
        p = self.server.prompt["1"]["inputs"]
        self.assertRegex(p["front"], r"^[a-f0-9]{32}\.png$")
        self.assertEqual([p[k] for k in ("left", "back", "right")], ["", "", ""])
        self.assertEqual((p["engine"], p["resolution"]), ("pixal3d", 1024))
        self.assertEqual(
            sum(path == "upload/image" for _, path, _ in self.server.calls), 1
        )

    def test_multiview_default_and_override_use_identical_view_flags(self):
        self.enable_ultratex()
        examples = self.invoke("capabilities")["data"]["tasks"]["multiview"]["examples"]
        with contextlib.chdir(self.root):
            for view in ("front", "left", "back", "right"):
                (self.root / (view + ".png")).write_bytes(view.encode())
            for cmd, engine, views, res in (
                (examples["trellis_four"].split()[1:-1], "trellis", {"front","left","back","right"}, 1024),
                (examples["pixal3d_single"].split()[1:-1], "pixal3d", {"front"}, 1024),
                (examples["pixal3d_front_back"].split()[1:-1], "pixal3d", {"front","back"}, 1024),
                (["multiview","front.png","--right","right.png","--left","left.png","--quality","preview"],
                 "trellis", {"front","left","right"}, 512),
            ):
                with self.subTest(cmd=cmd):
                    self.server.uploads.clear()
                    p = self.mesh_prompt(cmd)
                    self.assertEqual((p["engine"], p["resolution"], p["texture_tilt"]), (engine, res, 0))
                    self.assertEqual(self.server.uploads, {p[v]: v.encode() for v in views})
                    for unused in {"left","right","back"} - views:
                        self.assertEqual(p[unused], "")

    def test_multiview_default_never_switches_to_pixal(self):
        front = self.root / "front.png"
        front.write_bytes(b"front")
        result = self.call("multiview", str(front), "--submit-only", expected=2)
        self.assertEqual(result["error"]["code"], "INVALID_INPUT")
        self.assertIn("comfy-bridge trellis", result["error"]["message"])
        self.assertFalse(result["data"]["submitted"])
        self.assertFalse(self.server.calls)

    def test_multiview_uploads(self):
        self.enable_presets()
        a, b = self.root / "front.png", self.root / "side.webp"
        a.write_bytes(b"one")
        b.write_bytes(b"two")
        self.call(
            "multiview",
            str(a),
            "--left",
            str(b),
            "--engine",
            "pixal3d",
            "--submit-only",
        )
        p = self.server.prompt["1"]["inputs"]
        self.assertEqual(
            (p["engine"], p["resolution"], p["back"]), ("pixal3d", 1024, "")
        )
        self.assertRegex(p["front"], r"^[a-f0-9]{32}\.png$")
        self.assertRegex(p["left"], r"^[a-f0-9]{32}\.webp$")
        self.assertEqual(
            sum(path == "upload/image" for _, path, _ in self.server.calls), 2
        )

    def test_invalid_cross_options_are_offline(self):
        a, b = self.root / "a.png", self.root / "b.png"
        a.write_bytes(b"a")
        b.write_bytes(b"b")
        for argv in [
            ["multiview", str(a), "--engine", "trellis"],
            ["multiview", str(a), "--engine", "pixal3d", "--resolution", "512"],
            ["multiview", str(a), "--left", str(a), "--engine", "pixal3d"],
            ["multiview", str(a), "--left", str(a), "--engine", "trellis"],
            [
                "multiview",
                str(a),
                "--back",
                str(b),
                "--engine",
                "pixal3d",
                "--resolution",
                "512",
            ],
            [
                "multiview",
                str(a),
                "--back",
                str(b),
                "--engine",
                "trellis",
                "--fov",
                "30",
            ],
            ["transition", RID, RID],
            ["transition", RID, RID, "--engine", "motionbricks", "--seconds", "1"],
            ["transition", RID, RID, "--engine", "motionbricks", "--seed", "42"],
            ["transition", RID, RID, "--engine", "motionbricks", "--prompt", "walk"],
            ["transition", RID, RID, "--engine", "kimodo", "--seconds", "0.1"],
            ["transition", RID, RID, "--engine", "kimodo", "--end-frame", "-2"],
            ["views", RID, "--part", "../body"],
        ]:
            with self.subTest(argv=argv):
                self.call(*argv, expected=2)
        self.assertEqual(self.server.calls, [])

    def test_transition_checks_both_dependencies_before_wake(self):
        self.server.job = receipt()
        self.call(
            "transition",
            RID,
            "b" * 32,
            "--engine",
            "kimodo",
            "--submit-only",
            expected=4,
        )
        self.assertFalse(
            any(p == "system_stats" or m == "POST" for m, p, _ in self.server.calls)
        )

    def test_transition_reuses_single_source_and_maps_frames(self):
        self.server.job = receipt()
        self.call(
            "transition",
            RID,
            RID,
            "--engine",
            "kimodo",
            "--end-frame",
            "20",
            "--start-frame",
            "40",
            "--placement",
            "world",
            "--seconds",
            "0.6",
            "--submit-only",
        )
        p = self.server.prompt["1"]["inputs"]
        self.assertEqual(
            (p["from_id"], p["to_id"], p["end_frame"], p["start_frame"]),
            (RID, RID, 20, 40),
        )
        self.assertEqual(
            sum(p == "comfy3d/jobs/" + RID for _, p, _ in self.server.calls), 1
        )

    def test_cut_outside_clip_never_wakes(self):
        self.server.job = dict(receipt(), info={"frames": 21, "fps": 30})
        self.call(
            "transition",
            RID,
            RID,
            "--engine",
            "kimodo",
            "--end-frame",
            "21",
            expected=2,
        )
        self.assertFalse(any(p == "system_stats" for _, p, _ in self.server.calls))

    def test_status_wait_returns_latest_without_fetch_or_wake(self):
        self.server.job = dict(receipt(), status="queued")
        self.call("status", RID, "--wait", "0")
        self.server.job = dict(receipt(), status="failed")
        value = self.call("status", RID, "--wait", "10")
        self.assertEqual(value["data"]["status"], "failed")
        self.assertFalse(
            any(p in ("system_stats", "view") for _, p, _ in self.server.calls)
        )

    def test_transition_checks_resampled_length_before_wake(self):
        for count, fps, extra in [
            (60, 60, ["--end-frame", "4"]),
            (60, 30, ["--start-frame", "57"]),
            (4500, 30, []),
        ]:
            self.server.job = dict(receipt(), info={"frames": count, "fps": fps})
            self.call("transition", RID, RID, "--engine", "kimodo", *extra, expected=2)
        self.assertFalse(any(p == "system_stats" for _, p, _ in self.server.calls))

    def test_speech_default_prompt(self):
        line = "[whispers] 조용히 따라와."
        job = self.call("speech", line, "--submit-only")["data"]
        self.assertEqual(job["task"], "speech")
        self.assertEqual(self.server.prompt, {"1": {
            "class_type": "Comfy3D_speech",
            "inputs": {
                "text": line, "direction": "", "language": "ko", "voice": "any",
                "takes": 5, "seed": 42, "request_id": job["id"],
            },
        }})
        self.assertFalse(self.server.uploads)

    def test_voice_profile_sends_only_worker_inputs(self):
        source = self.root / "private speaker.WAV"
        with wave.open(str(source), "wb") as clip:
            clip.setparams((1, 2, 16000, 0, "NONE", ""))
            clip.writeframes(b"\x00\x04\x00\xfc" * 8000)
        path = str(self.root / "private name")
        self.call("voice", "create", path, "--language", "en",
                  "--reference", str(source), "--reference-text", "Hi!")
        self.assertEqual(self.server.calls, [])
        self.server.node_info = {"input": {"optional": {"reference": ["STRING"], "reference_text": ["STRING"]}}}
        self.call("speech", "Stay!", "--direction", "Call out.", "--profile", path,
                  "--request-id", RID, "--submit-only")
        name, = self.server.uploads
        self.assertRegex(name, r"^[a-f0-9]{32}\.wav$")
        self.assertEqual(self.server.uploads[name], source.read_bytes())
        self.assertEqual(self.server.prompt["1"]["inputs"], {
            "text": "Stay!", "direction": "Call out.", "language": "en", "voice": "any",
            "takes": 3, "seed": 42, "reference": name, "reference_text": "Hi!", "request_id": RID,
        })

    def test_speech_reference_and_recovery(self):
        path = self.root / "voice sample.WAV"
        with wave.open(str(path), "wb") as clip:
            clip.setparams((1, 2, 16000, 0, "NONE", ""))
            clip.writeframes(b"\x00\x04\x00\xfc" * 8000)
        args = [
            "speech", "[laughs] We made it!", "--language", "en", "--voice", "female",
            "--direction", "Surprised", "--takes", "2", "--seed", "2147483647",
            "--reference", str(path), "--reference-text", "Ready?",
            "--request-id", RID, "--submit-only",
        ]
        # Neither a voice upload nor a prompt is sent to a node missing the transcript field.
        fields = {"reference": ["STRING"]}
        self.server.node_info = {"input": {"optional": fields}}
        failed = self.call(*args, expected=3)
        self.assertEqual(failed["error"]["code"], "NODE_INCOMPATIBLE")
        self.assertEqual(failed["error"]["field"], "reference_text")
        self.assertEqual(failed["data"], {"submitted": False})
        self.assertFalse(any(m == "POST" for m, _, _ in self.server.calls))

        fields["reference_text"] = ["STRING"]
        self.server.disconnect = True
        unknown = self.call(*args, expected=4)
        self.assertEqual(unknown["error"]["code"], "SUBMISSION_UNKNOWN")
        self.assertEqual(unknown["data"], {"id": RID})
        self.assertEqual(unknown["error"]["next_command"], "comfy-bridge status " + RID)
        attempt = self.invoke("recent")["data"]["attempts"][0]
        self.assertEqual((attempt["id"], attempt["task"]), (RID, "speech"))
        self.assertEqual(set(attempt), {"id", "task", "attempted_at"})
        name, = self.server.uploads
        self.assertRegex(name, r"^[a-f0-9]{32}\.wav$")
        self.assertEqual(self.server.uploads[name], path.read_bytes())
        self.assertEqual(self.server.prompt["1"]["inputs"], {
            "text": "[laughs] We made it!", "direction": "Surprised", "language": "en",
            "voice": "female", "takes": 2, "seed": 2147483647, "reference": name,
            "reference_text": "Ready?", "request_id": RID,
        })

        takes = [
            {
                "index": i, "seed": seed, "wav": f"take-{i:02d}.wav", "ogg": f"take-{i:02d}.ogg",
                "seconds": 4.2, "generation_seconds": 0.8, "warnings": [],
            }
            for i, seed in enumerate((2147483647, 0), 1)
        ]
        descriptor = receipt()["files"][0]
        files = [dict(descriptor, filename=t[k]) for t in takes for k in ("wav", "ogg")]
        job = dict(receipt(), task="speech", files=files, info={"takes": takes})
        self.server.job = job
        called = len(self.server.calls)
        self.assertEqual(self.call("status", RID)["data"], job)
        self.assertEqual(self.call(*args, expected=4)["error"]["code"], "JOB_EXISTS")
        for _ in range(2):
            fetched = self.call("fetch", RID, "--out", str(self.root))["data"]
            self.assertEqual(fetched["info"], job["info"])
            self.assertEqual(fetched["files"], files)
        for item in files:
            self.assertEqual((self.root / RID / item["filename"]).read_bytes(), CONTENT)
        self.assertEqual(json.loads((self.root / RID / "receipt.json").read_bytes()), job)
        self.assertEqual(sum(p == "view" for _, p, _ in self.server.calls), 4)
        self.assertFalse(any(wake for _, _, wake in self.server.calls[called:]))
        self.assertEqual([p for m, p, _ in self.server.calls if m == "POST"], ["upload/image", "prompt"])

    def test_gemx_documented_video_defaults(self):
        spec = self.invoke("capabilities")["data"]["tasks"]["gemx"]
        self.assertEqual(spec["model"], "GEM-X")
        example = spec["examples"]["video"]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            parser().parse_args(["gemx", "--help"])
        self.assertIn(example, out.getvalue())
        self.assertIn("motion-preview.json", out.getvalue())
        self.assertFalse(self.server.calls)

        _, command, filename, submit = example.split()
        path = self.root / filename
        path.write_bytes(CONTENT)
        job = self.call(command, str(path), submit)["data"]
        self.assertEqual(job["task"], "gemx")
        self.assertEqual(set(self.server.prompt), {"1"})
        node = self.server.prompt["1"]
        self.assertEqual(node["class_type"], "Comfy3D_gemx")
        self.assertEqual(node["inputs"], {
            "file": next(iter(self.server.uploads)), "camera": "static",
            "postprocess": True, "request_id": job["id"],
        })
        self.assertEqual([p for m, p, _ in self.server.calls if m == "POST"], ["upload/image", "prompt"])

    def test_segmentation_and_rig_defaults_in_catalog_and_help(self):
        catalog = self.invoke("capabilities")["data"]
        tasks = catalog["tasks"]
        self.assertEqual(tasks["rig"]["model"], "SkinTokens")
        self.assertEqual(tasks["rig"]["inputs"]["mode"]["default"], "auto")
        segment = tasks["segment"]
        self.assertEqual(segment["constraints"]["default_engine"], "cpu_shape")
        engines = segment["constraints"]["by_engine"]
        self.assertEqual(engines["cpu_shape"]["source"]["job_types"], ["trellis", "multiview", "segment"])
        self.assertEqual(engines["geosam2"]["source"]["job_types"], ["views"])
        self.assertTrue(engines["cpu_shape"]["split"])
        self.assertFalse(engines["geosam2"]["split_default"])
        self.assertEqual(engines["geosam2"]["required"], ["parts"])
        self.assertIn("workflows/3d/segment-geosam2.json", catalog["examples_only"])
        inputs = segment["inputs"]
        self.assertTrue(inputs["source"]["required"])
        self.assertTrue(inputs["source"]["positional"])
        for name in ("parts", "part", "view", "split"):
            self.assertFalse(inputs[name]["required"])
            self.assertEqual(inputs[name]["cli"], "--" + name)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            parser().parse_args(["segment", "--help"])
        for cmd in segment["examples"].values():
            self.assertIn(cmd, out.getvalue())
        self.assertIn("CPU shape segmentation (default)", out.getvalue())
        self.assertIn("info.parts", out.getvalue())
        self.assertFalse(self.server.calls)

    def enable_shape(self):
        self.server.node_info = {"input": {"optional": {
            "file": ["STRING", {"default": ""}],
            "part": ["STRING", {"default": ""}],
        }}}

    def test_segment_plain_glb_automatically_splits_and_uploads_once(self):
        self.enable_shape()
        path = self.root / "private gear.GLB"
        path.write_bytes(CONTENT)
        job = self.call("segment", str(path), "--submit-only")["data"]
        self.assertEqual(job["task"], "segment")
        graph = self.server.prompt["1"]
        self.assertEqual(graph["class_type"], "Comfy3D_segment")
        p = graph["inputs"]
        self.assertRegex(p["file"], r"^[a-f0-9]{32}\.glb$")
        self.assertEqual(self.server.uploads, {p["file"]: CONTENT})
        self.assertEqual(p, {"file": p["file"], "part": "", "split": True, "request_id": job["id"]})
        self.assertEqual([p for m, p, _ in self.server.calls if m == "POST"], ["upload/image", "prompt"])

    def test_segment_cpu_job_sources_and_follow_up_skin_tokens(self):
        self.enable_shape()
        for task in ("trellis", "multiview", "segment"):
            self.server.job = dict(receipt(), task=task)
            job = self.call("segment", RID, "--split", "--submit-only")["data"]
            self.assertEqual(self.server.prompt["1"]["inputs"],
                             {"file": RID, "part": "", "split": True, "request_id": job["id"]})
        for cmd in ("segment", "rig"):
            self.server.job = dict(receipt(), task="segment",
                                   info={"engine": "cpu_shape", "parts": {"part_01": {"filename": "part-001.glb"}}})
            self.call(cmd, RID, "--part", "part_01", "--submit-only")
            p = self.server.prompt["1"]["inputs"]
            self.assertEqual((p["file"], p["part"]), (RID, "part_01"))
            if cmd == "segment":
                self.assertTrue(p["split"])
                self.assertNotIn("parts", p)
            else:
                self.assertEqual(p["mode"], "auto")
        self.assertFalse(self.server.uploads)

    def test_segment_with_points_preserves_geosam2_on_older_workers(self):
        path = self.root / "points.json"
        points = [{"name": "handle", "positive_points": [[11, 954]]}]
        path.write_text(json.dumps(points))
        template = json.loads((ROOT / "workflows/3d/segment-geosam2.json").read_text())["1"]
        for flags, view, split in (([], 0, False), (["--view", "11", "--split"], 11, True),
                                   (["--view", "0", "--no-split"], 0, False)):
            self.server.job = dict(receipt(), task="views")
            job = self.call("segment", RID, "--parts", str(path), *flags, "--submit-only")["data"]
            graph = self.server.prompt["1"]
            self.assertEqual(graph["class_type"], template["class_type"])
            self.assertEqual(set(graph["inputs"]), set(template["inputs"]))
            self.assertEqual(graph["inputs"], {
                "context_id": RID, "parts": json.dumps(points, separators=(",", ":")),
                "split": split, "view": view, "request_id": job["id"],
            })
        self.assertFalse(self.server.uploads)

    def test_segment_invalid_options_rejected_offline(self):
        path = self.root / "gear.glb"
        path.write_bytes(CONTENT)
        points = self.root / "points.json"
        points.write_text('[{"name":"p","positive_points":[[1,2]]}]')
        for args in (
            [RID, "--view", "0"],
            [RID, "--no-split"],
            [RID, "--part", "../x"],
            [str(path), "--part", "x"],
            [str(path), "--parts", str(points)],
            [RID, "--parts", str(points), "--part", "x"],
            [RID, "--parts", str(points), "--view", "12"],
            [RID, "--parts", str(points), "--view", "-1"],
        ):
            with self.subTest(args=args):
                result = self.call("segment", *args, expected=2)
                self.assertEqual(result["error"]["code"], "INVALID_INPUT")
                self.assertEqual(result["data"], {"submitted": False})
        self.assertFalse(self.server.calls)

    def test_segment_wrong_job_or_part_rejected_before_wake(self):
        points = self.root / "points.json"
        points.write_text('[{"name":"p","positive_points":[[1,2]]}]')
        for task, flags in (("views", []), ("rig", []), ("trellis", ["--parts", str(points)]),
                            ("trellis", ["--part", "p"]), ("segment", ["--part", "missing"])):
            self.server.job = dict(receipt(), task=task, info={"parts": {}})
            error = self.call("segment", RID, *flags, expected=2)
            self.assertEqual(error["error"]["code"], "INVALID_DEPENDENCY")
            self.assertEqual(error["data"]["submitted"], False)
            if task == "views":
                self.assertIn("--parts", error["error"]["message"])
        self.assertFalse(any(p == "system_stats" or m == "POST" for m, p, _ in self.server.calls))

    def test_segment_cpu_rejects_legacy_worker_before_upload(self):
        path = self.root / "gear.glb"
        path.write_bytes(CONTENT)
        for inputs in ({"context_id": ["STRING"]}, {"file": ["INT"]}, {"file": ["STRING"]}):
            self.server.node_info = {"input": {"required": inputs}}
            error = self.call("segment", str(path), "--submit-only", expected=3)
            self.assertEqual(error["error"]["code"], "NODE_INCOMPATIBLE")
            self.assertEqual(error["data"], {"submitted": False})
        self.assertFalse(any(m == "POST" for m, _, _ in self.server.calls))

    def test_part_is_not_a_skin_and_invalid_options_are_actionable(self):
        result = self.call(
            "rig", RID, "--mode", "weights", "--part", "head", expected=2
        )
        self.assertEqual(result["error"]["field"], "part")
        self.assertEqual(result["error"]["next_command"], "comfy-bridge rig --help")
        self.assertFalse(self.server.calls)

    def test_split_part_and_weights_routing(self):
        self.server.job = dict(
            receipt(),
            task="segment",
            info={"parts": {"head": {"filename": "part-001.glb"}}},
        )
        self.call("views", RID, "--part", "head", "--submit-only")
        self.assertEqual(self.server.prompt["1"]["inputs"]["part"], "head")
        self.server.job = dict(receipt(), task="rig")
        self.call("rig", RID, "--mode", "weights", "--postprocess", "--submit-only")
        opts = self.server.prompt["1"]["inputs"]
        self.assertTrue(opts["postprocess"])
        self.assertEqual(opts["mode"], "weights")

    def test_bad_part_and_dependency(self):
        self.server.job = dict(receipt(), task="segment", info={"parts": {}})
        self.call("rig", RID, "--part", "head", "--submit-only", expected=2)
        self.call("rig", RID, "--mode", "weights", "--submit-only", expected=2)
        self.assertFalse(any(p == "system_stats" for _, p, _ in self.server.calls))

    def test_upload_uses_generated_name(self):
        self.enable_presets()
        path = self.root / "personal input.png"
        path.write_bytes(CONTENT)
        self.call("trellis", str(path), "--submit-only")
        self.assertNotIn(b"personal", self.server.upload)
        self.assertIn(CONTENT, self.server.upload)
        self.assertRegex(
            self.server.prompt["1"]["inputs"]["file"], r"^[a-f0-9]{32}\.png$"
        )

    def test_job_state_failures(self):
        for state, code in (("queued", "WAIT_TIMEOUT"), ("failed", "JOB_FAILED")):
            self.server.job = {"id": RID, "status": state}
            result = self.call("fetch", RID, "--timeout", "0", expected=4)
            self.assertEqual(result["error"]["code"], code)
            self.assertEqual(result["data"]["id"], RID)
        self.server.job = {"id": "b" * 32, "status": "completed"}
        self.assertEqual(
            self.call("status", RID, expected=3)["error"]["code"], "PROTOCOL_ERROR"
        )

    def test_integrity_and_collision(self):
        self.server.job = receipt()
        self.server.artifact = b"wrong"
        err = self.call("fetch", RID, "--out", str(self.root), expected=5)
        self.assertEqual(err["error"]["code"], "INTEGRITY_MISMATCH")
        self.assertEqual(list((self.root / RID).iterdir()), [])
        target = self.root / RID / "test.bin"
        target.write_bytes(b"local")
        self.assertEqual(
            self.call("fetch", RID, "--out", str(self.root), expected=5)["error"][
                "code"
            ],
            "OUTPUT_CONFLICT",
        )
        self.assertEqual(target.read_bytes(), b"local")

    def test_unsafe_manifest(self):
        for name in [
            "../a",
            "x/y",
            r"x\y",
            "receipt.JSON",
            "x.",
            "NUL.txt",
            "LPT1",
            "a:b",
        ]:
            r = receipt()
            r["files"][0]["filename"] = name
            with self.assertRaises(BridgeError):
                manifest(r)
        r = receipt()
        r["files"].append(dict(r["files"][0], filename="TEST.bin"))
        with self.assertRaises(BridgeError):
            manifest(r)
        r = receipt()
        r["files"][0]["subfolder"] = "somewhere-else"
        with self.assertRaises(BridgeError):
            manifest(r)

    def test_symlink_refused(self):
        other = self.root / "other"
        other.mkdir()
        try:
            (self.root / RID).symlink_to(other, target_is_directory=True)
        except OSError:
            self.skipTest("Symlink privilege unavailable")
        with self.assertRaises(BridgeError):
            fetch(self.client, receipt(), self.root)
        self.assertFalse(list(other.iterdir()))

    def test_tunnel_and_cleanup(self):
        cfg = Settings("ssh", 9876, "test-alias", {}, self.root)
        with (
            patch("comfy_bridge.transport.subprocess.Popen") as popen,
            patch("socket.create_connection"),
        ):
            p = popen.return_value
            p.poll.return_value = None
            p.wait.side_effect = [subprocess.TimeoutExpired("ssh", 4), 0]
            with self.assertRaises(RuntimeError), tunnel(cfg) as port:
                self.assertIn(
                    f"127.0.0.1:{port}:127.0.0.1:9876", popen.call_args.args[0]
                )
                raise RuntimeError
            p.terminate.assert_called_once()
            p.kill.assert_called_once()
            self.assertEqual(p.wait.call_count, 2)

    def test_unavailable_tunnel_has_no_fallback(self):
        with patch("comfy_bridge.transport.subprocess.Popen", side_effect=OSError):
            value = self.invoke(
                "doctor", "--transport", "ssh", "--host", "test-alias", expected=3
            )
        self.assertEqual(value["error"]["code"], "TUNNEL_FAILED")
        self.assertFalse(self.server.calls)


class GalleryTests(unittest.TestCase):
    def setUp(self):
        from comfy_bridge.gallery import serve

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.job = self.root / RID
        self.job.mkdir()
        self.data = self.job / "test.bin"
        self.data.write_bytes(CONTENT)
        self.record = self.job / "receipt.json"
        self.record.write_text(json.dumps(receipt()), encoding="utf-8")
        self.path = "/asset/" + RID + "/test.bin"
        self.server = serve(self.root, 0, assets={"/": b"viewer"})
        thread = threading.Thread(
            target=self.server.serve_forever, args=(0.02,), daemon=True
        )
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def get(self, path, headers=None, method="GET"):
        from http.client import HTTPConnection

        client = HTTPConnection(*self.server.server_address, timeout=5)
        try:
            client.request(method, path, headers=headers or {})
            response = client.getresponse()
            return response.status, response.headers, response.read()
        finally:
            client.close()

    def test_offline_gallery_only_serves_manifest_files(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        (self.job / "local.txt").write_text("local notes")
        status, _, data = self.get("/api/jobs")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["items"][0]["id"], RID)
        status, headers, data = self.get(self.path)
        self.assertEqual((status, data), (200, CONTENT))
        self.assertEqual(headers["Content-Type"], "application/octet-stream")
        self.assertIn("attachment", headers["Content-Disposition"])
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        for path in (
            self.path.replace("test.bin", "local.txt"),
            "/../local.txt",
            "/%2e%2e/local.txt",
            "/.gallery/notes",
        ):
            self.assertEqual(self.get(path)[0], 404)
        self.assertNotEqual(self.get("/api/jobs", method="POST")[0], 200)

    def test_gallery_keeps_texture_provenance(self):
        job = receipt()
        job["task"] = "multiview"
        job["info"] = {
            "texture": {"requested": "auto", "applied": "ultratex"},
            "options": {"texture": "auto"},
        }
        self.record.write_text(json.dumps(job), encoding="utf-8")
        status, _, data = self.get("/api/jobs")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["items"][0]["info"], job["info"])

    def test_integrity_checked_on_each_read(self):
        self.assertEqual(self.get(self.path)[0], 200)
        self.data.write_bytes(b"x" * len(CONTENT))
        self.assertEqual(self.get(self.path)[0], 409)
        self.data.unlink()
        value = json.loads(self.get("/api/jobs")[2])
        self.assertEqual(value, {"items": [], "skipped": 1})
        self.assertEqual(self.get(self.path)[0], 404)

    def test_refuse_cross_origin_and_foreign_host(self):
        for header in (
            {"Host": "example.org"},
            {"Origin": "https://example.org"},
            {"Sec-Fetch-Site": "cross-site"},
        ):
            self.assertEqual(self.get("/api/jobs", header)[0], 403)
        navigation = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"}
        self.assertEqual(self.get("/", navigation)[0], 200)
        self.assertEqual(self.get(self.path, navigation)[0], 403)

    def test_bad_receipts_do_not_break_catalog(self):
        for i, bad in enumerate(
            ("not JSON", "[]", '{"a":NaN}', json.dumps({**receipt(), "info": []}))
        ):
            folder = self.root / str(i)
            folder.mkdir()
            (folder / "receipt.json").write_text(bad)
        value = json.loads(self.get("/api/jobs")[2])
        self.assertEqual(len(value["items"]), 1)
        self.assertEqual(value["skipped"], 4)

    def test_refuse_linked_files_and_aliases(self):
        real = self.job / "unlisted.bin"
        self.data.rename(real)
        try:
            self.data.symlink_to(real)
        except OSError:
            self.skipTest("Symlink privilege unavailable")
        self.assertEqual(self.get(self.path)[0], 404)
        self.assertEqual(json.loads(self.get("/api/jobs")[2])["items"], [])

    def test_reject_unverified_viewer_dependency(self):
        from comfy_bridge.gallery import install_assets

        with self.assertRaises(BridgeError) as error:
            install_assets(self.data)
        self.assertEqual(error.exception.code, "VIEWER_INTEGRITY")


if __name__ == "__main__":
    unittest.main()
