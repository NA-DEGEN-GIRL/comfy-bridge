"""Durable request IDs and safe recovery across hosts."""

import json
import os
import time
import uuid
from pathlib import Path

from . import JOB_ID, BridgeError, check_id
from .artifacts import fetch
from .config import user_dir
from .transport import NETWORK_ERRORS
from .workflows import TASKS, validate


def journal():
    return user_dir("state") / "journal"


def record(rid, task):
    folder = journal()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / (check_id(rid) + ".json")
    try:
        with path.open("x", encoding="utf-8") as stream:
            json.dump(dict(id=rid, task=task, attempted_at=int(time.time())), stream)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        raise BridgeError(
            "REQUEST_RECORDED",
            "This ID has a previous local submission attempt. Check status.",
            exit_code=4,
            job_id=rid,
            next_command="comfy-bridge status " + rid,
        ) from None


def recent(limit):
    folder = journal()
    paths = [p for p in folder.glob("*.json") if JOB_ID.fullmatch(p.stem) and not p.is_symlink()]
    rows = []
    for p in sorted(paths, key=lambda f: f.stat().st_mtime_ns, reverse=True)[:limit]:
        try:
            value = json.loads(p.read_text(encoding="utf-8"))
            task = value.get("task")
            if task in TASKS and p.stem == value.get("id"):
                rows.append(dict(id=p.stem, task=task, attempted_at=int(value["attempted_at"])))
                continue
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass
        rows.append(dict(id=p.stem, task=None, attempted_at=None))
    return {"attempts": rows}


def lookup(client, rid):
    try:
        return client.lookup(rid)
    except BridgeError as exc:
        if exc.code == "NOT_FOUND":
            raise BridgeError(
                "JOB_NOT_FOUND",
                "No job found. Verify the gateway and ID before resubmitting.",
                exit_code=4,
                job_id=rid,
                next_command="comfy-bridge status " + rid,
            ) from None
        raise


def wait(client, rid, timeout):
    deadline = time.monotonic() + timeout
    while True:
        result = lookup(client, rid)
        if result["status"] == "completed":
            return result
        if result["status"] == "failed":
            raise BridgeError(
                "JOB_FAILED",
                str(result.get("error_message") or "Worker reported a failure.")[:480],
                exit_code=4,
                job_id=rid,
                next_command="comfy-bridge status " + rid,
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BridgeError(
                "WAIT_TIMEOUT",
                "Wait budget expired. The job may still be running.",
                exit_code=4,
                retry=True,
                job_id=rid,
                next_command="comfy-bridge fetch " + rid,
            )
        time.sleep(min(2, remaining))


def preflight(args):
    if args.cmd in ("status", "fetch"):
        check_id(args.id)
    if args.cmd in TASKS:
        if args.request_id is not None:
            check_id(args.request_id)
        return validate(args)
    return None


def submit(client, args, inputs, rid):
    params, upload, dependency = inputs
    if args.request_id:
        try:
            client.lookup(rid)
        except BridgeError as exc:
            if exc.code != "NOT_FOUND":
                raise
        else:
            raise BridgeError(
                "JOB_EXISTS",
                "The job ID is already registered. Check status.",
                exit_code=4,
                job_id=rid,
                next_command="comfy-bridge status " + rid,
            )
        if (journal() / (rid + ".json")).exists():
            raise BridgeError(
                "REQUEST_RECORDED",
                "This ID has a previous local submission attempt. Check status.",
                exit_code=4,
                job_id=rid,
                next_command="comfy-bridge status " + rid,
            )
    if dependency:
        previous, tasks = dependency
        result = lookup(client, previous)
        if result["status"] != "completed" or result.get("task") not in tasks:
            raise BridgeError(
                "INVALID_DEPENDENCY",
                "Expected a completed job of type " + " or ".join(tasks),
                job_id=previous,
                next_command="comfy-bridge status " + previous,
            )
    client.prepare(args.cmd, args.gpu_wait)
    if upload:
        params["file"] = client.upload(upload)
    record(rid, args.cmd)
    # No automatic retry from here. A lost HTTP response is not a rejection.
    try:
        return client.submit(args.cmd, params, rid)
    except BridgeError as exc:
        if exc.code in {"JOB_EXISTS", "REQUEST_REJECTED"}:
            exc.job_id = rid
            if exc.code == "JOB_EXISTS":
                exc.next_command = "comfy-bridge status " + rid
            raise
        raise unknown(rid) from None
    except (*NETWORK_ERRORS, KeyboardInterrupt):
        raise unknown(rid) from None


def unknown(rid):
    return BridgeError(
        "SUBMISSION_UNKNOWN",
        "The gateway may have accepted this ID. Check status before any new submission.",
        exit_code=4,
        job_id=rid,
        next_command="comfy-bridge status " + rid,
    )


def execute(client, args, inputs):
    health = client.health()
    if args.cmd == "doctor":
        return dict(health, transport=args.transport_name, live_nodes_checked=False)
    if args.cmd == "status":
        return lookup(client, args.id)
    if args.cmd in TASKS:
        rid = args.request_id or uuid.uuid4().hex
        pid = submit(client, args, inputs, rid)
        if args.submit_only:
            return dict(
                id=rid,
                task=args.cmd,
                prompt_id=pid,
                status="submitted",
                next_command="comfy-bridge status " + rid,
            )
    else:
        rid = args.id
    try:
        return fetch(client, wait(client, rid, args.timeout), Path(args.out))
    except BridgeError as exc:
        exc.job_id = rid
        if not exc.next_command:
            exc.next_command = "comfy-bridge fetch " + rid
        raise
    except OSError:
        raise BridgeError(
            "LOCAL_IO",
            "Cannot write result files. Check the directory and available space.",
            exit_code=5,
            job_id=rid,
            next_command="comfy-bridge fetch " + rid + " --out DIR",
        ) from None
    except KeyboardInterrupt:
        raise BridgeError(
            "INTERRUPTED",
            "Local wait interrupted. The server job may continue.",
            exit_code=130,
            job_id=rid,
            next_command="comfy-bridge status " + rid,
        ) from None
