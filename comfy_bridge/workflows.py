"""The CLI parser and the machine-readable command catalog share these definitions."""

import argparse
import json
import re
from pathlib import Path

from . import JOB_ID, BridgeError, check_id

SEED = {"type": "int", "min": 0, "max": 2147483647, "default": 42}
GLB = {"type": "source", "extensions": [".glb"], "job_types": ["trellis", "segment"]}
TASKS = {
    "trellis": {
        "model": "TRELLIS.2",
        "output": "textured GLB",
        "inputs": {
            "source": {"type": "source", "extensions": [".png", ".webp", ".jpg", ".jpeg"]},
            "resolution": {"type": "int", "choices": [512, 1024, 1536], "default": 512},
            "atlas": {"type": "int", "choices": [512, 1024, 2048, 4096], "default": 1024},
            "seed": SEED,
        },
    },
    "kimodo": {
        "model": "Kimodo",
        "output": "motion BVH, NPZ and JSON",
        "inputs": {
            "prompt": {"type": "text", "max_chars": 1200},
            "seconds": {"type": "float", "min": 1, "max": 10, "default": 3.0},
            "steps": {"type": "int", "min": 1, "max": 100, "default": 30},
            "seed": SEED,
        },
    },
    "gemx": {
        "model": "GEM-X",
        "output": "motion NPZ, JSON and PT",
        "inputs": {
            "source": {"type": "source", "extensions": [".mp4", ".mov", ".mkv", ".webm"]},
            "camera": {"type": "text", "choices": ["static", "background"], "default": "static"},
            "postprocess": {"type": "bool", "default": True},
        },
    },
    "rig": {
        "model": "SkinTokens",
        "output": "rigged GLB",
        "inputs": {
            "source": GLB,
            "seed": SEED,
            "beams": {"type": "int", "min": 1, "max": 10, "default": 10},
        },
    },
    "views": {
        "model": "GeoSAM2 preparation",
        "output": "12 PNG views and a context ID",
        "inputs": {"source": GLB},
    },
    "segment": {
        "model": "GeoSAM2",
        "output": "segmented GLB and part masks",
        "inputs": {
            "context_id": {"type": "job_id", "job_types": ["views"]},
            "view": {"type": "int", "min": 0, "max": 11, "default": 0},
            "parts": {"type": "json_file", "required_flag": True},
        },
    },
}
MAX_FILE = 511 * 1024**2


def catalog():
    commands = {}
    for name, spec in TASKS.items():
        args = {}
        for key, param in spec["inputs"].items():
            flag = "default" in param or "required_flag" in param
            args[key] = {
                **param,
                "cli": "--" + key if flag else key,
                "positional": not flag,
                "required": "default" not in param,
            }
            if param["type"] == "bool":
                args[key]["negative_flag"] = "--no-" + key
        commands[name] = dict(spec, inputs=args, node="Comfy3D_" + name)
    return {
        "scope": "client_catalog",
        "live_checked": False,
        "transport": ["direct", "ssh"],
        "commands": {
            "version": "installed build",
            "config": "resolved settings, alias redacted",
            "doctor": "passive gateway check",
            "recent": "local submission IDs",
            "status": "status ID",
            "fetch": "fetch ID [--timeout SECONDS] [--out DIR]",
        },
        "tasks": commands,
        "submit_options": {
            "--submit-only": "return after acceptance",
            "--request-id": "32 lowercase hex characters",
            "--gpu-wait": "seconds to retry busy GPU, default 0",
            "--timeout": "job wait in seconds, default 120 on submit or 3600 on fetch",
            "--out": "local parent directory, default ./comfy-bridge-results",
        },
        "max_upload_bytes": MAX_FILE,
        "examples_only": ["workflows/3d/trellis-native.json"],
    }


def add_inputs(parser, task):
    for name, spec in TASKS[task]["inputs"].items():
        kwargs = {}
        flag = "default" in spec or "required_flag" in spec
        if "default" in spec:
            kwargs["default"] = spec["default"]
        if spec.get("required_flag"):
            kwargs["required"] = True
        if "choices" in spec:
            kwargs["choices"] = spec["choices"]
        if spec["type"] == "bool":
            kwargs["action"] = argparse.BooleanOptionalAction
        else:
            kwargs["type"] = {"int": int, "float": float}.get(spec["type"], str)
        if "min" in spec:
            kwargs["help"] = f"{spec['min']} to {spec['max']}"
        if "extensions" in spec:
            kwargs["help"] = ", ".join(spec["extensions"]) + (
                " or a completed trellis/segment ID" if "job_types" in spec else ""
            )
        parser.add_argument("--" + name if flag else name, **kwargs)


def invalid(message):
    raise BridgeError("INVALID_INPUT", message)


def parts_file(name):
    path = Path(name)
    try:
        if not path.is_file() or path.stat().st_size > 512 * 1024:
            invalid("Supply a parts JSON file up to 512 KiB.")
        rows = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        invalid("Cannot read parts JSON.")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 32:
        invalid("Use 1 to 32 named parts.")
    seen = {"unclassified"}
    for row in rows:
        if not isinstance(row, dict) or set(row) - {"name", "positive_points", "negative_points"}:
            invalid("Bad part properties.")
        name = row.get("name")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9._-]{0,63}", name)
            or name in seen
        ):
            invalid("Each part needs a unique ASCII name starting with a letter.")
        seen.add(name)
        for key in ("positive_points", "negative_points"):
            pts = row.get(key, [])
            if not isinstance(pts, list) or len(pts) > 64 or (key == "positive_points" and not pts):
                invalid("Use 1 to 64 positive points and up to 64 negative points per part.")
            for point in pts:
                if (
                    not isinstance(point, list)
                    or len(point) != 2
                    or any(type(v) is not int or not 0 <= v < 1024 for v in point)
                ):
                    invalid("Use integer [x,y] pixels from 0 to 1023.")
    return json.dumps(rows, allow_nan=False, separators=(",", ":"))


def validate(args):
    params, upload, dependency = {}, None, None
    for key, spec in TASKS[args.cmd]["inputs"].items():
        value = getattr(args, key)
        if "min" in spec and not spec["min"] <= value <= spec["max"]:
            invalid(f"{key} must be from {spec['min']} to {spec['max']}.")
        if "max_chars" in spec and (not value.strip() or len(value) > spec["max_chars"]):
            invalid(f"{key} must contain 1 to {spec['max_chars']} characters.")
        if spec["type"] == "json_file":
            value = parts_file(value)
        if spec["type"] == "job_id":
            dependency = (check_id(value), spec["job_types"])
        if spec["type"] == "source":
            if "job_types" in spec and JOB_ID.fullmatch(value):
                dependency = (value, spec["job_types"])
                params["file"] = value
            else:
                upload = Path(value)
                if upload.suffix.lower() not in spec["extensions"] or not upload.is_file():
                    invalid(
                        "Select an existing input file of type " + ", ".join(spec["extensions"]) + "."
                    )
                if not 0 < upload.stat().st_size <= MAX_FILE:
                    invalid("The input must be nonempty and at most 511 MiB.")
            continue
        params[key] = value
    return params, upload, dependency
