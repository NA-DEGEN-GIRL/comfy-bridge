"""Install a self-contained snapshot of the checked-in CLI without pip or network."""

import io
import json
import os
import shlex
import subprocess
import sys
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
    with zipfile.ZipFile(io.BytesIO(source)) as tree, zipfile.ZipFile(output, "w") as app:
        app.comment = ARCHIVE
        files = {k: tree.read(k) for k in tree.namelist() if k.endswith(".py") and k.count("/") == 1}
        files["__main__.py"] = b"from comfy_bridge.__main__ import main\nraise SystemExit(main())\n"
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


def install(prefix):
    if sys.version_info < (3, 11):  # noqa: UP036 - guard the standalone installer
        raise SystemExit("Python 3.11 or newer is required.")
    commit, payload = build()
    app = prefix / "share" / "comfy-bridge" / "client.pyz"
    windows = os.name == "nt"
    exe = prefix / "bin" / ("comfy-bridge.cmd" if windows else "comfy-bridge")
    if exe.is_symlink() or (exe.exists() and MARK.encode() not in exe.read_bytes()[:200]):
        raise SystemExit("Refusing to replace an unmanaged launcher.")
    if app.is_symlink():
        raise SystemExit("Refusing to replace a linked archive.")
    if app.exists():
        with zipfile.ZipFile(app) as old:
            if old.comment != ARCHIVE:
                raise SystemExit("Refusing to replace an unmanaged archive.")
    if windows:
        python = sys.executable.replace("%", "%%")
        launcher = (
            f"@rem {MARK}\r\n@echo off\r\nsetlocal DisableDelayedExpansion\r\n"
            f'"{python}" -I -X utf8 "%~dp0..\\share\\comfy-bridge\\client.pyz" %*\r\n'
            "exit /b %errorlevel%\r\n"
        )
    else:
        launcher = (
            f"#!/bin/sh\n# {MARK}\n"
            f'exec {shlex.quote(sys.executable)} -I -X utf8 {shlex.quote(str(app))} "$@"\n'
        )
    atomic(app, payload, 0o600)
    atomic(exe, launcher.encode(), 0o700)
    print(json.dumps({"revision": commit, "launcher": str(exe), "archive": str(app)}))


if __name__ == "__main__":
    install(Path.home() / ".local")
