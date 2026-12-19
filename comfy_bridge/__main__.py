"""Command-line entry point. Every operation writes exactly one JSON document."""

import argparse
import json
import signal
import sys

from . import VERSION, BridgeError
from .config import settings
from .jobs import execute, preflight, recent
from .transport import connect
from .workflows import TASKS, add_inputs, catalog

try:
    from ._build import REVISION
except ImportError:
    REVISION = "source"


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        raise BridgeError("USAGE", message, next_command="comfy-bridge capabilities")


def integer(lo, hi):
    def parse(text):
        value = int(text)
        if not lo <= value <= hi:
            raise argparse.ArgumentTypeError(f"expected an integer between {lo} and {hi}")
        return value

    return parse


def parser():
    shared = Parser(add_help=False, argument_default=argparse.SUPPRESS)
    shared.add_argument("--json", action="store_true", help="JSON is the default output")
    shared.add_argument("--config", help="absolute path to a TOML config")
    shared.add_argument("--transport", choices=["direct", "ssh"])
    shared.add_argument("--host", help="OpenSSH host alias")
    shared.add_argument(
        "--port", type=integer(1, 65535), help="gateway port on its own loopback interface"
    )
    root = Parser(
        prog="comfy-bridge",
        parents=[shared],
        description="Submit and recover Comfy3D jobs from either host.",
    )
    subs = root.add_subparsers(dest="cmd", required=True)
    for cmd, desc in (
        ("version", "show installed revision"),
        ("capabilities", "offline catalog with arguments"),
        ("config", "inspect resolved config without SSH alias"),
        ("doctor", "passive gateway check"),
        ("recent", "list local submission attempts"),
        ("status", "read a job by ID"),
        ("fetch", "wait for a job and verify its files"),
    ):
        p = subs.add_parser(cmd, parents=[shared], help=desc)
        if cmd == "recent":
            p.add_argument("--limit", type=integer(1, 100), default=10)
        if cmd in {"status", "fetch"}:
            p.add_argument("id")
        if cmd == "fetch":
            add_download(p)
    for task, spec in TASKS.items():
        p = subs.add_parser(task, parents=[shared], help=spec["model"] + " -> " + spec["output"])
        add_inputs(p, task)
        p.add_argument("--submit-only", action="store_true", help="return the job ID on acceptance")
        p.add_argument("--request-id", help="unique 32-character lowercase hex ID")
        p.add_argument(
            "--gpu-wait",
            type=integer(0, 86400),
            default=0,
            help="seconds to wait if the selected GPU is busy",
        )
        add_download(p, timeout=120)
    return root


def add_download(p, timeout=3600):
    p.add_argument(
        "--out", default="comfy-bridge-results", help="parent of the job-specific result folder"
    )
    p.add_argument(
        "--timeout",
        type=integer(0, 604800),
        default=timeout,
        help=f"job wait budget in seconds (default {timeout})",
    )


def run(args):
    if args.cmd == "version":
        return {"version": VERSION, "revision": REVISION}
    if args.cmd == "capabilities":
        return {"version": VERSION, **catalog()}
    if args.cmd == "config":
        return settings(args, inspect=True).public()
    if args.cmd == "recent":
        return recent(args.limit)
    inputs = preflight(args)
    cfg = settings(args)
    args.transport_name = cfg.transport
    with connect(cfg) as client:
        return execute(client, args, inputs)


def main(argv=None):
    command = None
    try:
        args = parser().parse_args(argv)
        command = args.cmd
        data = run(args)
        error = None
    except BridgeError as exc:
        error = exc
    except KeyboardInterrupt:
        error = BridgeError("INTERRUPTED", "Operation interrupted.", exit_code=130)
    except OSError:
        error = BridgeError(
            "LOCAL_IO", "Check the local files, directory permissions and free space.", exit_code=5
        )
    except (ValueError, KeyError, TypeError, RecursionError):
        error = BridgeError("PROTOCOL_ERROR", "Invalid response or data.", exit_code=3)
    if error:
        data = {"id": error.job_id} if error.job_id else None
        if data and error.submitted is not None:
            data["submitted"] = error.submitted
    envelope = dict(
        schema_version=1,
        ok=not error,
        command=command,
        data=data,
        error=error.details() if error else None,
    )
    print(json.dumps(envelope, allow_nan=False, separators=(",", ":")), flush=True)
    return error.exit_code if error else 0


def entrypoint():
    for name in ("SIGHUP", "SIGTERM"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.default_int_handler)
    return main()


if __name__ == "__main__":
    sys.exit(entrypoint())
