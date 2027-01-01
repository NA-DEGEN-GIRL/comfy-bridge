"""List, verify or explicitly download the model files in the reference installation."""
import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
MANIFEST = json.loads((HERE / "models.json").read_text(encoding="utf-8"))
EXTRA = {
    "trellis": {"background"}, "pixal": {"background", "vae"},
    "native": {"background", "vae"}, "mv-adapter": set(),
}


def rows(profiles):
    available = {g["profile"] for g in MANIFEST["groups"]}
    selected = set(profiles)
    if "all" in selected:
        selected = available
    if selected - available:
        raise ValueError("Unknown profile. Choose from " + ", ".join(sorted(available)))
    for name in list(selected):
        selected.update(EXTRA.get(name, ()))
    for group in MANIFEST["groups"]:
        if group["profile"] in selected:
            for entry in group["files"]:
                yield group, entry


def check(path, size, sha, fast=False):
    if not path.is_file():
        return "missing"
    if path.stat().st_size != size:
        return "size"
    if not fast:
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != sha:
                return "sha256"
    return None


def download(group, name, stream, cache):
    if "repository" in group:
        from huggingface_hub import hf_hub_download
        path = hf_hub_download(repo_id=group["repository"], revision=group["revision"],
                               filename=name, cache_dir=cache)
        with open(path, "rb") as source:
            shutil.copyfileobj(source, stream)
    elif "github" in group:
        # GitHub raw serves pointer files for LFS. Only the two binary files use media.
        host = "media.githubusercontent.com/media" if name.endswith((".onnx", ".npz")) else "raw.githubusercontent.com"
        url = f"https://{host}/{group['github']}/{group['revision']}/{name}"
        with urllib.request.urlopen(url, timeout=180) as source:
            shutil.copyfileobj(source, stream)
    else:
        with tempfile.TemporaryFile(dir=cache) as archive:
            with urllib.request.urlopen(group["zip"], timeout=180) as source:
                shutil.copyfileobj(source, archive)
            with zipfile.ZipFile(archive) as z:
                member, = [i for i in z.infolist() if Path(i.filename).name == name]
                with z.open(member) as source:
                    shutil.copyfileobj(source, stream)


def install(root, group, row, cache):
    name, dest, size, sha = row
    path = root / dest
    if path.exists() or path.is_symlink():
        raise FileExistsError("Refusing to replace " + dest)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / "download.part"
        with staged.open("xb") as tmp:
            download(group, name, tmp, cache)
        if check(staged, size, sha):
            raise ValueError("Downloaded file does not match the manifest")
        os.link(staged, path)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("plan", "verify", "fetch"))
    p.add_argument("profiles", nargs="*")
    p.add_argument("--root", type=Path)
    p.add_argument("--fast", action="store_true", help="verify file sizes only")
    p.add_argument("--cache", type=Path, help="private download cache for fetch")
    a = p.parse_args()
    if a.fast and a.action != "verify":
        p.error("--fast applies only to verify")
    if a.action != "plan" and not (a.root and a.root.is_dir()):
        p.error("provide an existing installation with --root")
    if a.action == "fetch" and not a.profiles:
        p.error("name the profiles to download")
    try:
        entries = list(rows(a.profiles or ["all"]))
    except ValueError as exc:
        p.error(str(exc))
    failed = []
    if a.action == "plan":
        for name in sorted({g["profile"] for g, _ in entries}):
            files = [item for g, item in entries if g["profile"] == name]
            print(f"{name:15} {len(files):3} files  {sum(f[2] for f in files) / 2**30:7.2f} GiB")
    else:
        for group, row in entries:
            name, dest, size, sha = row
            issue = check(a.root / dest, size, sha, a.fast)
            if issue == "missing" and a.action == "fetch":
                try:
                    print("Fetching", dest, flush=True)
                    install(a.root, group, row, a.cache or a.root / "scratch/downloads")
                    issue = None
                except Exception as exc:
                    # Download errors can contain signed URLs. Do not log them.
                    issue = type(exc).__name__
            if issue:
                failed.append(dest)
                print(issue, dest, file=sys.stderr)
    print(json.dumps({"action": a.action, "files": len(entries), "bytes": sum(f[2] for _, f in entries),
                      "size_only": a.fast, "failed": len(failed)}))
    return 1 if failed else 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
