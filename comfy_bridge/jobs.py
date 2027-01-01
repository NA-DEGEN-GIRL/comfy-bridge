"""Durable request IDs and safe recovery across hosts."""

import json
import os
import shlex
import time
import uuid
from pathlib import Path

from . import JOB_ID, BridgeError, check_id
from .artifacts import fetch
from .config import user_dir
from .transport import NETWORK_ERRORS
from .workflows import (
    TASKS,
    check_face_support,
    check_pose_support,
    check_reference_support,
    check_shape_support,
    check_size_support,
    prepare_texture,
    validate,
)


def journal():
    return user_dir("state") / "journal"


def validate_attempt(path, rid, task):
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
        if entry["id"] == rid and entry["task"] == task:
            return
    except (OSError, KeyError, ValueError, TypeError, RecursionError):
        pass
    raise BridgeError(
        "REQUEST_CONFLICT",
        "This ID has a different or unreadable local record.",
        exit_code=4,
        job_id=rid,
    )


def record(rid, task):
    folder = journal()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / (check_id(rid) + ".json")
    try:
        with path.open("x", encoding="utf-8") as stream:
            json.dump(
                {"id": rid, "task": task, "attempted_at": int(time.time())}, stream
            )
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        # A caller explicitly reusing an ID must have passed the live 404 check.
        # The gateway's atomic reservation, not this host-local journal, arbitrates races.
        validate_attempt(path, rid, task)


def recent(limit):
    folder = journal()
    paths = [
        p
        for p in folder.glob("*.json")
        if JOB_ID.fullmatch(p.stem) and not p.is_symlink()
    ]
    rows = []
    for p in sorted(paths, key=lambda f: f.stat().st_mtime_ns, reverse=True)[:limit]:
        try:
            value = json.loads(p.read_text(encoding="utf-8"))
            task = value.get("task")
            if task in TASKS and p.stem == value.get("id"):
                rows.append(
                    {
                        "id": p.stem,
                        "task": task,
                        "attempted_at": int(value["attempted_at"]),
                    }
                )
                continue
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass
        rows.append({"id": p.stem, "task": None, "attempted_at": None})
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
            ) from None
        raise


def fetch_hint(rid, out):
    command = "comfy-bridge fetch " + rid
    if out == "comfy-bridge-results":
        return command
    # A local copyable hint only. Never interpolate worker data or connection flags.
    if any(ord(c) < 32 for c in out) or (os.name == "nt" and any(c in out for c in "‘’‚‛")):
        return command + " --out DIR"
    quoted = "'" + out.replace("'", "''") + "'" if os.name == "nt" else shlex.quote(out)
    return command + (" --out=" if out.startswith("-") else " --out ") + quoted


def failed_job(rid, result):
    return BridgeError(
        "JOB_FAILED",
        str(result.get("error_message") or "Worker reported a failure.")[:480],
        exit_code=4,
        job_id=rid,
        next_command="comfy-bridge status " + rid,
    )


def wait(client, rid, timeout, *, status_only=False):
    deadline = time.monotonic() + timeout
    retries, reconnect = 0, False
    while True:
        try:
            if reconnect:
                client.reconnect()
            result = lookup(client, rid)
            retries, reconnect = 0, False
        except BridgeError as exc:
            delay = 2**retries
            if (
                exc.code
                not in {"CONNECTION_FAILED", "SERVICE_UNAVAILABLE", "TUNNEL_FAILED"}
                or retries >= 3
                or time.monotonic() + delay >= deadline
            ):
                raise
            reconnect = reconnect or exc.code != "SERVICE_UNAVAILABLE"
            retries += 1
            time.sleep(delay)
            continue
        if result["status"] == "completed":
            return result
        if status_only and (
            result["status"] == "failed" or time.monotonic() >= deadline
        ):
            return result
        if result["status"] == "failed":
            raise failed_job(rid, result)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if status_only:
                return result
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
    params, uploads, dependencies = inputs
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
        prior = journal() / (rid + ".json")
        if prior.exists():
            validate_attempt(prior, rid, args.cmd)
    transition_frames = 0
    for previous, tasks in dependencies.items():
        result = lookup(client, previous)
        if result["status"] != "completed" or result.get("task") not in tasks:
            hint = (
                ". To use a views ID with GeoSAM2, add --parts points.json."
                if args.cmd == "segment" and result.get("task") == "views" and "context_id" not in params
                else ""
            )
            raise BridgeError(
                "INVALID_DEPENDENCY",
                "Expected a completed job of type " + " or ".join(tasks) + hint,
                job_id=previous,
                next_command="comfy-bridge status " + previous,
            )
        if params.get("part") and params["part"] not in result.get("info", {}).get(
            "parts", {}
        ):
            raise BridgeError(
                "INVALID_DEPENDENCY",
                "Use a name listed in info.parts of a completed segment job that exported part GLBs.",
            )
        if args.cmd == "kimodo":
            info = result.get("info") or {}
            count, fps = info.get("frames"), info.get("fps")
            if (type(count) is not int or not 1 <= count <= 9000
                    or type(fps) not in (int, float) or not 1 <= fps <= 240
                    or not any(f.get("filename") == "motion.npz" for f in result.get("files", []))):
                raise BridgeError("INVALID_DEPENDENCY", "Expected a motion with frame metadata and motion.npz.")
            if "at" not in params and count < 3:
                raise BridgeError("INVALID_DEPENDENCY", "Clip guidance needs at least three source frames.")
            for key in ("reference_frame", "prepare", "recover"):
                if params.get(key, -1) >= count:
                    raise BridgeError("INVALID_INPUT", f"{key} must be a source frame from 0 to {count - 1}.",
                                      field=key)
        if args.cmd == "transition":
            info = result.get("info", {})
            count = info.get("frames")
            if type(count) is int and (
                (args.from_id == previous and args.end_frame >= count)
                or (args.to_id == previous and args.start_frame >= count)
            ):
                raise BridgeError(
                    "INVALID_INPUT", "Cut frame is outside the source clip."
                )
            fps = info.get("fps")
            if type(count) is int and type(fps) in (int, float) and 1 <= fps <= 240:
                spans = []
                if args.from_id == previous:
                    spans.append(count - 1 if args.end_frame < 0 else args.end_frame)
                if args.to_id == previous:
                    spans.append(count - 1 - args.start_frame)
                for span in spans:
                    retained = round(span * 30 / fps) + 1
                    if retained < 4:
                        raise BridgeError(
                            "INVALID_INPUT",
                            "Keep at least four frames per side after conversion to 30 Hz.",
                        )
                    transition_frames += retained
                if transition_frames + 180 > 9000:
                    raise BridgeError(
                        "INVALID_INPUT",
                        "Retain at most 8820 source frames in total at 30 Hz.",
                    )
    node = client.prepare(args.cmd, args.gpu_wait)
    if args.cmd == "kimodo" and "reference" in params:
        check_pose_support(node, params)
    if args.cmd == "segment" and "context_id" not in params:
        check_shape_support(node)
    if "reference" in uploads:
        check_reference_support(node)
    if "faces" in params:
        check_face_support(node, params["faces"], params.get("quality"))
    if "max_size_mb" in params:
        check_size_support(node, params["max_size_mb"])
    if "texture" in params:
        prepare_texture(node, params)
    for field, upload in uploads.items():
        params[field] = client.upload(upload)
    record(rid, args.cmd)
    # No automatic retry from here. A lost HTTP response is not a rejection.
    args.prompt_attempted = True
    try:
        return client.submit(args.cmd, params, rid)
    except BridgeError as exc:
        if exc.code in {"JOB_EXISTS", "REQUEST_REJECTED"}:
            exc.job_id = rid
            if exc.code == "JOB_EXISTS":
                exc.next_command = "comfy-bridge status " + rid
            raise
        if exc.code in {"SERVICE_UNAVAILABLE", "GPU_BUSY", "HTTP_ERROR"}:
            # Assignment can fail after the gateway reserves the ID. Confirm a
            # terminal failure once, passively. Anything else remains uncertain.
            try:
                result = client.lookup(rid)
            except (BridgeError, *NETWORK_ERRORS, KeyboardInterrupt, ValueError, KeyError, TypeError, RecursionError):
                raise unknown(rid) from None
            if (isinstance(result, dict) and result.get("id") == rid
                    and result.get("task") == args.cmd and result.get("status") == "failed"):
                failure = failed_job(rid, result)
                failure.submitted = True
                raise failure from None
        raise unknown(rid) from None
    except (*NETWORK_ERRORS, KeyboardInterrupt, ValueError, KeyError, TypeError, RecursionError):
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
        return wait(client, args.id, args.wait, status_only=True)
    if args.cmd in TASKS:
        rid = args.request_id or uuid.uuid4().hex
        pid = submit(client, args, inputs, rid)
        if args.submit_only:
            return {
                "id": rid,
                "task": args.cmd,
                "prompt_id": pid,
                "status": "submitted",
                "next_command": "comfy-bridge status " + rid,
            }
    else:
        rid = args.id
    try:
        return fetch(client, wait(client, rid, args.timeout), Path(args.out))
    except BridgeError as exc:
        exc.job_id = rid
        if exc.code not in {"JOB_FAILED", "JOB_NOT_FOUND"}:
            exc.next_command = fetch_hint(rid, args.out)
        if args.cmd in TASKS:
            exc.retry = False
            exc.submitted = True
        raise
    except (
        OSError,
        KeyboardInterrupt,
        ValueError,
        TypeError,
        KeyError,
        RecursionError,
    ) as exc:
        if isinstance(exc, KeyboardInterrupt):
            error = BridgeError(
                "INTERRUPTED",
                "Local wait interrupted. The server job may continue.",
                exit_code=130,
                next_command="comfy-bridge status " + rid,
            )
        elif isinstance(exc, OSError):
            error = BridgeError(
                "LOCAL_IO",
                "Cannot write result files. Check the directory and available space.",
                exit_code=5,
                next_command="comfy-bridge fetch " + rid + " --out DIR",
            )
        else:
            error = BridgeError(
                "PROTOCOL_ERROR",
                "Invalid job response.",
                exit_code=3,
                next_command="comfy-bridge status " + rid,
            )
        error.job_id = rid
        if args.cmd in TASKS:
            error.submitted = True
        raise error from None
