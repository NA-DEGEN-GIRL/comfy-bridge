"""Prepare a new Linux user installation without touching a running service."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent
SOURCES = json.loads((HERE / "sources.json").read_text(encoding="utf-8"))
NODES = ("trellis", "kimodo", "gemx", "rig", "views", "segment", "multiview", "transition", "speech")


def git(path, *args):
    return subprocess.check_output(["git", "-C", path, *args]).decode("utf-8").strip()


def create(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def link(src, dst):
    if dst.is_symlink() and dst.resolve() == src.resolve():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.symlink_to(src)


def copy_new(src, dst):
    if dst.is_symlink():
        raise ValueError("Unexpected symlink at " + str(dst))
    if dst.exists() and dst.read_bytes() == src.read_bytes():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    with dst.open("xb") as stream:
        stream.write(src.read_bytes())


def stage(root, weights=None, scratch=None):
    # Avoid systemd unit specifiers, control characters and ambiguous shell paths.
    if not re.fullmatch(r"/[A-Za-z0-9._/-]+", str(root)) or root.is_relative_to(HERE.parent):
        raise ValueError("Choose a new absolute path outside the checkout with simple characters")
    for path in (weights, scratch):
        if path is not None and (not path.is_dir() or path.resolve().is_relative_to(HERE.parent)):
            raise ValueError("Use existing data directories outside the checkout")
    if weights and scratch and weights.resolve() == scratch.resolve():
        raise ValueError("Keep weights and scratch separate")
    tracked = git(HERE, "ls-files", "-z", "--", "runtime").rstrip("\0").split("\0")
    if "runtime/gateway.py" not in tracked:
        raise ValueError("Use a Git checkout containing the server runtime")
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    for rel in tracked:
        source = HERE / rel
        target = root / Path(rel).relative_to("runtime")
        if source.is_symlink() or not source.is_file():
            raise ValueError("Unexpected runtime file " + rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.name == "comfy-3d.service":
            target.write_text(source.read_text().replace("@ROOT@", str(root)))
        else:
            shutil.copyfile(source, target)
    for name, path in (("weights", weights), ("scratch", scratch)):
        if path is None:
            (root / name).mkdir()
        else:
            link(path.resolve(), root / name)
    for name in ("logs", ".private", "runs/input", "runs/output/comfy3d", "runs/jobs",
                 "runs/pending", "runs/user", "vendor/kimodo/cache"):
        (root / name).mkdir(exist_ok=True, parents=True)
    subprocess.run([sys.executable, "-B", root / "workflows.py"], cwd=root, check=True)
    graphs = root / "runs/user/default/workflows/Comfy3D"
    shutil.copyfile(root / "native-ui.json", graphs / "07 TRELLIS.2 Native BF16.json")
    # The API catalog includes additional examples such as manual speech references.
    for src in (HERE.parent / "workflows/3d").glob("*.json"):
        if src.name in {n + ".json" for n in NODES} or src.name in {
                "segment-geosam2.json", "kimodo-pose.json", "speech-reference.json", "trellis-native.json"}:
            shutil.copyfile(src, root / "workflows" / src.name)
    link(root / "weights/kimodo", root / "vendor/kimodo/models")
    create(root / ".private/stage.json", {"revision": git(HERE, "rev-parse", "HEAD"), "root": str(root)})


def ensure_stage(root):
    if json.loads((root / ".private/stage.json").read_text())["root"] != str(root):
        raise ValueError("Configure a freshly staged root at its final path")


def sources(root):
    for rel, (repo, rev) in SOURCES.items():
        target = root / rel
        if not target.exists():
            subprocess.run(["git", "clone", "--no-checkout", "--filter=blob:none",
                            "https://github.com/" + repo + ".git", target], check=True)
        elif not (target / ".git").is_dir():
            raise ValueError("Expected a Git checkout at " + rel)
        if git(target, "remote", "get-url", "origin") != "https://github.com/" + repo + ".git":
            raise ValueError("Unexpected Git origin at " + rel)
        if git(target, "rev-parse", "HEAD") != rev or not git(target, "ls-files"):
            # Never reset existing files. A newly cloned --no-checkout tree has no index.
            if git(target, "ls-files") or any(p.name != ".git" for p in target.iterdir()):
                raise ValueError("Unexpected checkout at " + rel)
            git(target, "checkout", "--detach", rev)
        if git(target, "rev-parse", "HEAD") != rev:
            raise ValueError("Revision mismatch at " + rel)
        if (target / ".gitmodules").is_file():
            git(target, "submodule", "update", "--init", "--recursive")
    rig = root / "vendor/SkinTokens"
    patch = str(HERE / "patches/rig.patch")
    if subprocess.run(["git", "-C", rig, "apply", "--reverse", "--check", patch],
                      stderr=subprocess.DEVNULL).returncode:
        git(rig, "apply", "--check", patch)
        git(rig, "apply", patch)
    for part in ("models", "experiments"):
        link(root / "weights/rig" / part, rig / part)
    node = root / "ComfyUI/custom_nodes/comfy3d"
    link(root / "extension.py", node / "__init__.py")
    copy_new(root / "comfy3d.js", node / "web/comfy3d.js")


def configure(root, requested):
    sys.path.insert(0, str(root))
    import gpu
    import poolctl
    from storage import volumes
    if not requested:
        raise ValueError("Explicitly select at least one authorized GPU UUID with --gpu")
    mounts = volumes(root)
    hardware, selected = {}, {}
    for item in requested:
        uid, _, count = item.partition(":")
        if not gpu.ID.fullmatch(uid) or uid in selected or count not in ("", "1", "2"):
            raise ValueError("Expected one distinct GPU-UUID[:1|2] per --gpu")
        selected[uid] = int(count or "1")
    cpus = sorted(os.sched_getaffinity(0))
    threads = min(len(cpus), 16)
    policy = dict(version=1, gpu=list(selected), protected_gpus=[], nice=10, oom_score_adj=1000,
                  cpus=",".join(map(str, cpus)), threads=threads, max_parallel_blender=10,
                  runtimes={"blender": {"threads": min(threads, 8)}, "kimodo": {"text_encoder_device": "cuda"}})
    shared = gpu.SHARED.exists()
    if shared:
        policy = json.loads(gpu.SHARED.read_text())
    for uid, name, mem, addr in gpu.smi("gpu=uuid,name,memory.total,pci.bus_id"):
        if uid not in selected:
            continue
        gpu.select(policy, uid, [(uid, name)])
        if selected[uid] == 2 and int(mem) < 81920:
            raise ValueError("Only GPUs with at least 81920 MiB can use a second lane")
        hardware[uid] = dict(allowed=True, bus=poolctl.bus(addr), model=name, label=f"GPU {len(hardware)+1}")
    if hardware.keys() != selected.keys():
        raise ValueError("A selected UUID is absent on this machine")
    files = [(root / ".private/volumes.json", mounts),
             (poolctl.hardware, dict(version=1, gpus=hardware)),
             (poolctl.preference, dict(version=1, revision=1, selected=selected))]
    if not shared:
        files.append((gpu.CONFIG, policy))
    if any(f.exists() or f.is_symlink() for f, _ in files):
        raise ValueError("Configuration exists. Inspect it instead of overwriting it.")
    for path, data in files:
        create(path, data)
    poolctl.verify(selected)


def check(root):
    sys.path.insert(0, str(root))
    import poolctl
    from storage import verify_storage
    errors = []
    for name in ("node", "ffmpeg", "ffprobe", "nvidia-smi", "findmnt", "systemctl"):
        if not shutil.which(name):
            errors.append(name)
    for rel, (_, commit) in SOURCES.items():
        if not (root / rel / ".git").is_dir() or git(root / rel, "rev-parse", "HEAD") != commit:
            errors.append(rel + " revision")
    for rel in (".venv/bin/python", ".rig/bin/python", ".gem/bin/gem-infer", "vendor/kimodo/.venv/bin/python",
                "vendor/local-parts/.venv/bin/python", "vendor/trellis-mv/trellis-cli",
                "vendor/blender/blender", "vendor/zonos3-small/audiocpp_cli"):
        if not os.access(root / rel, os.X_OK):
            errors.append(rel)
    for rel in ("vendor/mv-adapter/raster.so", "vendor/mv-adapter/runtime.json",
                "vendor/zonos3-small/model_specs/zonos3_small.json", "vendor/trellis-mv/revision",
                "ComfyUI/comfy_extras/nodes_trellis2.py", "ComfyUI/comfy_extras/nodes_ultratex.py",
                "vendor/mv-adapter/mvadapter/models/attention_processor.py"):
        if not (root / rel).is_file():
            errors.append(rel)
    for rel, src in (("ComfyUI/custom_nodes/comfy3d/__init__.py", "extension.py"),
                     ("vendor/kimodo/models", "weights/kimodo"), ("vendor/SkinTokens/models", "weights/rig/models"),
                     ("vendor/SkinTokens/experiments", "weights/rig/experiments")):
        if not (root / rel).exists() or (root / rel).resolve() != (root / src).resolve():
            errors.append(rel)
    web = root / "ComfyUI/custom_nodes/comfy3d/web/comfy3d.js"
    if not web.is_file() or web.is_symlink() or web.read_bytes() != (root / "comfy3d.js").read_bytes():
        errors.append("stale or missing web/comfy3d.js")
    for test in (lambda: verify_storage(root), lambda: poolctl.verify(poolctl.config()["selected"])):
        try:
            test()
        except (ValueError, KeyError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            errors.append(str(exc))
    if errors:
        raise ValueError("Incomplete installation\n" + "\n".join(errors))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("stage", "sources", "configure", "check"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--weights", type=Path)
    parser.add_argument("--scratch", type=Path)
    parser.add_argument("--gpu", action="append")
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("Run this command on the Ubuntu GPU host")
    if (args.weights or args.scratch) and args.action != "stage":
        parser.error("The storage paths are fixed during stage")
    if args.gpu and args.action != "configure":
        parser.error("Use --gpu only with configure")
    root = args.root.resolve()
    try:
        if args.action == "stage":
            stage(root, args.weights, args.scratch)
        else:
            ensure_stage(root)
            if args.action == "sources":
                sources(root)
            elif args.action == "configure":
                configure(root, args.gpu)
            else:
                check(root)
        print(args.action, "OK")
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    os.umask(0o077)
    main()
