"""Fail closed when a configured runtime volume is missing or replaced."""
import json
import subprocess
from pathlib import Path


def volumes(root):
    result = {}
    for name in (".", "weights", "scratch"):
        target = (root / name).resolve(strict=True)
        if not target.is_dir():
            raise ValueError(f"Missing directory for {name}")
        uid = subprocess.check_output(
            ["findmnt", "--noheadings", "--raw", "--output", "UUID", "--target", str(target)],
            text=True, timeout=10,
        ).strip()
        if not uid or len(uid.splitlines()) != 1:
            raise ValueError(f"Expected a mounted filesystem with a UUID for {name}")
        result[name] = {"path": str(target), "uuid": uid}
    return result


def verify_storage(root):
    expected = json.loads((root / ".private/volumes.json").read_text())
    if volumes(root) != expected:
        raise RuntimeError("Runtime volume or path changed. Check mounts before starting.")
