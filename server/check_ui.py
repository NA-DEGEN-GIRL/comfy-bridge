"""Check the staged ComfyUI node catalog and graphs on CPU without submitting a job."""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import urllib.request

from rebuild import NODES, ensure_stage


def inspect(root, catalog):
    classes = {k for k in catalog if k.startswith("Comfy3D_")}
    expected = {"Comfy3D_" + name for name in NODES}
    if classes != expected:
        raise ValueError("Unexpected node catalog " + str(sorted(classes ^ expected)))
    ui = sorted((root / "runs/user/default/workflows/Comfy3D").glob("*.json"))
    api = sorted((root / "workflows").glob("*.json"))
    if len(ui) < 9 or len(api) < 13:
        raise ValueError("Missing UI or API examples")
    for path in ui:
        for node in json.loads(path.read_text())["nodes"]:
            name = node["type"]
            if name != "MarkdownNote" and name not in catalog:
                raise ValueError(f"{path.name} requires {name}")
    for path in api:
        for node in json.loads(path.read_text()).values():
            name = node["class_type"]
            signature = catalog[name]["input"]
            if name in expected:
                required = set(signature.get("required", {}))
                supplied = set(node["inputs"])
                unknown = supplied - required - set(signature.get("optional", {}))
                if unknown or required - supplied:
                    raise ValueError(f"Input mismatch in {path.name} for {name}")
    return {"nodes": len(classes), "ui": len(ui), "api": len(api)}


def smoke(root):
    ensure_stage(root)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def read(endpoint):
        with opener.open(f"http://127.0.0.1:{port}" + endpoint, timeout=10) as response:
            return response.read()

    with tempfile.TemporaryDirectory(dir=root / "scratch") as tmp, (root / "logs/ui-check.log").open("ab") as log:
        tmp = Path(tmp)
        for folder in ("input", "user", "output"):
            (tmp / folder).mkdir()
        cmd = [root / ".venv/bin/python", "-B", "-u", root / "ComfyUI/main.py",
               "--cpu", "--offline", "--disable-auto-launch", "--listen", "127.0.0.1",
               "--port", str(port), "--disable-smart-memory", "--cache-none",
               "--input-directory", tmp / "input", "--output-directory", tmp / "output",
               "--user-directory", tmp / "user", "--temp-directory", tmp / "temp",
               "--models-directory", root / "weights/native", "--database-url", "sqlite:///:memory:"]
        env = dict(os.environ, ROOT=str(root), WEIGHTS=str(root / "weights"), TMPDIR=str(tmp),
                   HF_HOME=str(tmp / "hf"), HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                   CUDA_VISIBLE_DEVICES="", PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")
        proc = subprocess.Popen(cmd, cwd=root / "ComfyUI", stdout=log, stderr=log, env=env)
        try:
            end = time.monotonic() + 150
            while proc.poll() is None and time.monotonic() < end:
                try:
                    catalog = json.loads(read("/api/object_info"))
                    break
                except OSError:
                    time.sleep(0.5)
            else:
                raise RuntimeError("CPU startup failed. Inspect logs/ui-check.log")
            result = inspect(root, catalog)
            scripts = json.loads(read("/api/extensions"))
            script = next((x for x in scripts if x.endswith("/comfy3d.js")), None)
            if not script or read(script) != (root / "comfy3d.js").read_bytes():
                raise ValueError("Missing or stale Comfy3D web extension")
            print(json.dumps({**result, "javascript": True, "submitted": False}))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    os.umask(0o077)
    smoke(parser.parse_args().root.resolve())
