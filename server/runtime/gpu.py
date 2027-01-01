"""Read the host resource policy, then lease one CUDA device for a process tree."""

import argparse
import contextlib
import csv
import fcntl
import json
import os
import re
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOME = Path.home()
SHARED = HOME / ".config/codex-skill-runtimes/resources.json"
CONFIG = SHARED if SHARED.exists() else ROOT / ".private/resources.json"
LOCKS = HOME / ".cache/codex-skill-runtimes/locks"
DEFAULT = "RTX PRO 4500"
ID = re.compile(r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\Z")


def permitted(allowed, uid):
    if (
        not isinstance(allowed, list)
        or not allowed
        or any(not isinstance(x, str) or not ID.fullmatch(x) for x in allowed)
    ):
        raise ValueError("GPU disabled or the host allow-list is unavailable")
    if uid.lower() not in {x.lower() for x in allowed}:
        raise ValueError("GPU is outside the host or runtime allow-list")


@contextlib.contextmanager
def selection_lock():
    """Lock across startup, active use and release, or one atomic preference change."""
    with (ROOT / ".gpu-selection.lock").open("a+") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BlockingIOError("ComfyUI is active. Retry when the GPU is released.") from None
        yield


def smi(query):
    result = subprocess.run(
        ["nvidia-smi", "--query-" + query, "--format=csv,noheader,nounits"],
        text=True,
        capture_output=True,
        timeout=12,
        check=True,
    )
    return [[v.strip() for v in row] for row in csv.reader(result.stdout.splitlines()) if row]


def select(policy, name, inventory):
    if policy.get("version") != 1 or not isinstance(policy.get("protected_gpus"), list):
        raise ValueError("Unsupported host resource policy")
    if any(not isinstance(s, str) or not ID.fullmatch(s) for s in policy["protected_gpus"]):
        raise ValueError("Malformed device policy")
    excluded = {s.lower() for s in policy["protected_gpus"]}
    if policy.get("gpu") == "cpu":
        raise ValueError("Host policy disables GPU execution")
    if not name or name == "default":
        name = DEFAULT
    matches = [
        (uid, model)
        for uid, model in inventory
        if (name == DEFAULT and DEFAULT in model)
        or name.lower() == uid.lower()
        or model.lower() == name.lower()
    ]
    if len(matches) != 1 or not ID.fullmatch(matches[0][0]):
        raise ValueError("Select one unique GPU by full name or UUID")
    uid, model = matches[0]
    if uid.lower() in excluded:
        raise ValueError("Protected GPU. Host policy must be updated by its operator first.")
    permitted(policy.get("gpu"), uid)
    return uid, model


def resolve(name=None):
    policy = json.loads(CONFIG.read_text())
    selector = ROOT / "gpu-choice"
    if name is None:
        name = selector.read_text().strip() if selector.exists() else "default"
    uid, model = select(policy, name, smi("gpu=uuid,name"))
    return policy, uid, model


def configure(policy, uid):
    cpus = set()
    for block in policy["cpus"].split(","):
        bounds = list(map(int, block.split("-")))
        cpus.update(range(bounds[0], bounds[-1] + 1))
    os.sched_setaffinity(0, cpus & os.sched_getaffinity(0))
    os.nice(max(0, policy.get("nice", 0) - os.nice(0)))
    adj = Path("/proc/self/oom_score_adj")
    adj.write_text(str(max(int(adj.read_text()), policy.get("oom_score_adj", 0))))
    threads = min(policy["threads"], len(os.sched_getaffinity(0)))
    for key in (
        "OMP_NUM_THREADS",
        "MKL_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
        "BLIS_NUM_THREADS",
        "VECLIB_MAXIMUM_THREADS",
    ):
        os.environ[key] = str(threads)
    os.environ.update(
        CUDA_DEVICE_ORDER="PCI_BUS_ID",
        CUDA_VISIBLE_DEVICES=uid,
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        HF_HUB_DISABLE_TELEMETRY="1",
        DO_NOT_TRACK="1",
        PYTHONNOUSERSITE="1",
    )
    return threads


def busy(uid):
    return any(g.lower() == uid.lower() for g, pid in smi("compute-apps=gpu_uuid,pid"))


@contextlib.contextmanager
def lease(uid):
    LOCKS.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (LOCKS / (uid + ".lock")).open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            if busy(uid):
                raise BlockingIOError("Device in use")
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--gpu")
    parser.add_argument("--select", action="store_true")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    opt = parser.parse_args()
    try:
        with selection_lock() if opt.select else contextlib.nullcontext():
            if opt.select and not opt.gpu:
                parser.error("--select requires --gpu")
            policy, uid, model = resolve(opt.gpu)
            if opt.select:
                tmp = ROOT / ("gpu-choice-" + str(os.getpid()))
                tmp.write_text(("default" if opt.gpu == "default" else uid) + "\n")
                tmp.chmod(0o600)
                tmp.replace(ROOT / "gpu-choice")
    except (BlockingIOError, ValueError) as exc:
        parser.error(str(exc))
    threads = configure(policy, uid)
    print(
        f"GPU {model} | protected devices excluded | CPU threads {threads} | occupied={busy(uid)}", flush=True
    )
    if opt.command:
        command = opt.command[1:] if opt.command[0] == "--" else opt.command
        while True:
            try:
                with lease(uid):
                    raise SystemExit(subprocess.call(command))
            except BlockingIOError:
                time.sleep(2)
