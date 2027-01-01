"""Build dependencies in a staged Linux installation. Run one phase at a time."""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import urllib.request

from rebuild import HERE, SOURCES, copy_new, create, ensure_stage, git, link

ENVS = {
    "core": (".venv", "3.12", "cu130"),
    "gem": (".gem", "3.12", "cu130"),
    "kimodo": ("vendor/kimodo/.venv", "3.11.13", "cu128"),
    "rig": (".rig", "3.11.13", "cu128"),
    "parts": ("vendor/local-parts/.venv", "3.11.13", "cu128"),
}
BLENDER = "https://download.blender.org/release/Blender4.5/blender-4.5.13-linux-x64.tar.xz"
BLENDER_SHA = "da4e69b06b75b9e642d106496c50e7e240218b411d2f6e18271c1d1d819cef91"


def run(*args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def install_env(root, name):
    directory, version, cuda = ENVS[name]
    venv = root / directory
    python = venv / "bin/python"
    if venv.is_symlink():
        raise ValueError("Use a dedicated virtual environment")
    if not python.exists():
        run("uv", "venv", "--python", version, venv)
    pip = ["uv", "pip", "install", "--python", python, "--no-deps"]
    specs = (HERE / "locks" / (name + ".txt")).read_text().splitlines()
    torch = [s for s in specs if "+cu" in s]
    run(*pip, "--index-url", "https://download.pytorch.org/whl/" + cuda, *torch)
    run(*pip, *(s for s in specs if s not in torch))
    if name == "gem":
        run(*pip, "-e", str(root / "vendor/GEM-X") + "[video]")
    if name == "kimodo":
        env = dict(os.environ, PATH=str(venv / "bin") + os.pathsep + os.environ["PATH"])
        run(*pip, "--no-build-isolation", root / "vendor/kimodo/source", env=env)
        run(python, "-c", "import kimodo, motion_correction._motion_correction")
    if name in ("core", "kimodo"):
        target, lock = (("mv-adapter/deps", "mv-adapter") if name == "core"
                        else ("motionbricks/ort", "motionbricks"))
        run(*pip, "--target", root / "vendor" / target, "-r", HERE / "locks" / (lock + ".txt"))
    run(python, "-c", "import torch; print(torch.__version__)")


def adapter(root):
    source = root / "source/mv-adapter"
    target = root / "vendor/mv-adapter"
    for rel in ("LICENSE", "mvadapter/__init__.py", "mvadapter/models/__init__.py",
                "mvadapter/models/attention_processor.py", "mvadapter/loaders/__init__.py",
                "mvadapter/loaders/custom_adapter.py", "mvadapter/schedulers/scheduler_utils.py",
                "mvadapter/schedulers/scheduling_shift_snr.py",
                "mvadapter/pipelines/pipeline_mvadapter_i2mv_sdxl.py"):
        copy_new(source / rel, target / rel)
    if not (target / "deps/diffusers").is_dir():
        raise ValueError("Install core first")
    if not (target / "raster.so").exists():
        run("g++", "-O3", "-std=c++17", "-fPIC", "-shared", target / "raster.cpp", "-o", target / "raster.so")
    if not (target / "runtime.json").exists():
        files = {f.relative_to(target).as_posix(): sha(f) for f in sorted(target.rglob("*"))
                 if f.is_file() and "models" != f.relative_to(target).parts[0]
                 and "__pycache__" not in f.parts and f.name != "hashes.json"}
        create(target / "runtime.json", files)


def blender(root):
    target = root / "vendor/blender"
    if target.exists():
        raise ValueError("Blender directory already exists")
    with tempfile.TemporaryDirectory(dir=root / "scratch") as tmp:
        archive = Path(tmp) / "blender.tar.xz"
        with urllib.request.urlopen(BLENDER, timeout=240) as source, archive.open("xb") as out:
            shutil.copyfileobj(source, out)
        if sha(archive) != BLENDER_SHA:
            raise ValueError("Blender archive does not match reference")
        target.mkdir()
        run("tar", "--extract", "--xz", "--file", archive, "--directory", target,
            "--strip-components=1", "--no-same-owner")
    run(target / "blender", "--version")


def build(root, name, jobs):
    audio = name == "audio"
    source = root / "source" / name
    build_dir = root / "build" / name
    target = root / "vendor" / ("zonos3-small" if audio else "trellis-mv")
    exe = "audiocpp_cli" if audio else "trellis-cli"
    flags = (["-DENGINE_ENABLE_CUDA=ON", "-DAUDIOCPP_MODEL_SET=custom", "-DAUDIOCPP_MODELS=zonos3_small",
              "-DAUDIOCPP_DEPLOYMENT_BUILD=OFF", "-DAUDIOCPP_BUILD_NATIVE_MODEL_MANAGER=OFF",
              "-DBUILD_SHARED_LIBS=OFF"] if audio else [
              "-DGGML_CUDA=ON", "-DGGML_NATIVE=OFF", "-DTRELLIS_WEBP=OFF", "-DBUILD_SHARED_LIBS=ON"])
    if os.environ.get("CUDAARCHS"):
        flags.append("-DCMAKE_CUDA_ARCHITECTURES=" + os.environ["CUDAARCHS"])
    toolkit = Path(os.environ["CUDA_HOME"]).resolve() if os.environ.get("CUDA_HOME") else None
    if toolkit:
        flags.extend([f"-DCUDAToolkit_ROOT={toolkit}", f"-DCMAKE_CUDA_COMPILER={toolkit}/bin/nvcc",
                      f"-DCMAKE_EXE_LINKER_FLAGS=-L{toolkit}/lib64"])
        if (toolkit / "include/cccl").is_dir():
            flags.append(f"-DCMAKE_CUDA_FLAGS=-I{toolkit}/include/cccl")
    run("cmake", "-S", source, "-B", build_dir, "-G", "Ninja", "-DCMAKE_BUILD_TYPE=Release", *flags)
    run("cmake", "--build", build_dir, "--target", exe, "--parallel", str(jobs))
    bins = build_dir / "bin" if audio else build_dir
    libs = target / "lib" if audio else target
    libs.mkdir(parents=True, exist_ok=True)
    copy_new(bins / exe, target / exe)
    (target / exe).chmod(0o700)
    for path in sorted(bins.glob("*.so*")):
        if path.is_symlink():
            link(libs / path.resolve().name, libs / path.name)
        else:
            copy_new(path, libs / path.name)
    if toolkit:
        for pattern in ("libcublas.so.*", "libcublasLt.so.*", "libcudart.so.*"):
            for path in (toolkit / "lib64").glob(pattern):
                if path.is_file():
                    link(path.resolve(), libs / path.name)
    if audio:
        spec = Path("model_specs/zonos3_small.json")
        copy_new(source / spec, target / spec)
    elif not (target / "revision").exists():
        (target / "revision").write_text(SOURCES["source/trellis"][1] + "\n")
    # The worker sets this exact search path. CUDA libraries must resolve here or system-wide.
    result = subprocess.check_output(["ldd", target / exe], text=True,
                                     env=dict(os.environ, LD_LIBRARY_PATH=str(libs)))
    if "not found" in result:
        raise ValueError("Resolve missing CUDA/shared libraries before use\n" + result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("phases", choices=[*ENVS, "adapter", "blender", "trellis", "audio"], nargs="+")
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()
    root = args.root.resolve()
    ensure_stage(root)
    os.chdir(root)
    for rel, (_, rev) in SOURCES.items():
        if git(root / rel, "rev-parse", "HEAD") != rev:
            raise ValueError("Check source revision at " + rel)
    for phase in args.phases:
        print("Installing", phase, flush=True)
        if phase in ENVS:
            install_env(root, phase)
        elif phase == "adapter":
            adapter(root)
        elif phase == "blender":
            blender(root)
        else:
            build(root, phase, args.jobs)


if __name__ == "__main__":
    os.umask(0o077)
    main()
