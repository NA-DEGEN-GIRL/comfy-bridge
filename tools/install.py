"""Install a self-contained snapshot of the checked-in CLI without pip or network."""

import io
import json
import os
import shlex
import subprocess
import sys
import sysconfig
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MARK = "comfy-bridge managed launcher v1"
ARCHIVE = b"comfy-bridge managed archive v1"


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def build():
    commit = git("rev-parse", "--verify", "HEAD").decode().strip()
    git("diff", "--quiet", commit, "--", "comfy_bridge", "tools/install.py")
    # git archive fixes the input to one revision and excludes ignored or untracked files.
    source = git("archive", "--format=zip", commit, "comfy_bridge")
    output = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(source)) as tree,
        zipfile.ZipFile(output, "w") as app,
    ):
        app.comment = ARCHIVE
        files = {
            k: tree.read(k)
            for k in tree.namelist()
            if k.endswith(".py") and k.count("/") == 1
        }
        for asset in ("index.html", "app.js", "scene.js", "style.css"):
            key = "comfy_bridge/web/" + asset
            files[key] = tree.read(key)
        files["__main__.py"] = (
            b"from comfy_bridge.__main__ import entrypoint\nraise SystemExit(entrypoint())\n"
        )
        files["comfy_bridge/_build.py"] = f'REVISION = "{commit}"\n'.encode()
        for name, content in sorted(files.items()):
            info = zipfile.ZipInfo(name, (2024, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            app.writestr(info, content)
    return commit, output.getvalue()


def atomic(path, data, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, dir=path.parent) as f:
            tmp = Path(f.name)
            f.write(data)
        tmp.chmod(mode)
        tmp.replace(path)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def windows_launcher(payload):
    """Use the native console launcher in the interpreter's bundled pip wheel."""
    import ensurepip

    platform = sysconfig.get_platform()
    stub = {"win-amd64": "t64", "win-arm64": "t64-arm", "win32": "t32"}.get(platform)
    wheels = Path(ensurepip.__file__).parent / "_bundled"
    for wheel in sorted(wheels.glob("pip-*.whl"), reverse=True):
        with zipfile.ZipFile(wheel) as bundle:
            name = f"pip/_vendor/distlib/{stub}.exe"
            if name in bundle.namelist():
                # Use CreateProcess argument passing. A batch file would reparse prompts and paths.
                shebang = f'#!"{sys.executable}" -I -X utf8\n'.encode()
                return bundle.read(name) + shebang + payload
    raise SystemExit(
        "The Windows installer needs a standard CPython distribution with bundled ensurepip."
    )


def managed_archive(path):
    if path.is_symlink():
        return False
    if not path.exists():
        return True
    if not zipfile.is_zipfile(path):
        return False
    with zipfile.ZipFile(path) as archive:
        return archive.comment == ARCHIVE


def install(prefix):
    if sys.version_info < (3, 11):  # noqa: UP036 - guard the standalone installer
        raise SystemExit("Python 3.11 or newer is required.")
    commit, payload = build()
    app = prefix / "share" / "comfy-bridge" / "client.pyz"
    windows = os.name == "nt"
    exe = prefix / "bin" / ("comfy-bridge.exe" if windows else "comfy-bridge")
    if not managed_archive(app):
        raise SystemExit("Refusing to replace an unmanaged archive.")
    if windows:
        if not managed_archive(exe):
            raise SystemExit("Refusing to replace an unmanaged launcher.")
        launcher = windows_launcher(payload)
    else:
        if exe.is_symlink() or (
            exe.exists() and MARK.encode() not in exe.read_bytes()[:200]
        ):
            raise SystemExit("Refusing to replace an unmanaged launcher.")
        launcher = (
            f"#!/bin/sh\n# {MARK}\n"
            f'exec {shlex.quote(sys.executable)} -I -X utf8 {shlex.quote(str(app))} "$@"\n'
        ).encode()
    atomic(app, payload, 0o600)
    atomic(exe, launcher, 0o700)
    print(json.dumps({"revision": commit, "launcher": str(exe), "archive": str(app)}))


if __name__ == "__main__":
    install(Path.home() / ".local")
