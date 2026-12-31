"""Command-line entry point. Every operation writes exactly one JSON document."""

import argparse
import json
import signal
import sys

from . import VERSION, BridgeError
from .config import settings
from .jobs import execute, preflight, recent
from .transport import connect
from .voices import LANGUAGES, create_profile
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
            raise argparse.ArgumentTypeError(
                f"expected an integer between {lo} and {hi}"
            )
        return value

    return parse


def parser():
    shared = Parser(add_help=False, argument_default=argparse.SUPPRESS)
    shared.add_argument(
        "--json", action="store_true", help="JSON is the default output"
    )
    shared.add_argument("--config", help="absolute path to a TOML config")
    shared.add_argument("--transport", choices=["direct", "ssh"])
    shared.add_argument("--host", help="OpenSSH host alias")
    shared.add_argument(
        "--port",
        type=integer(1, 65535),
        help="gateway port on its own loopback interface",
    )
    root = Parser(
        prog="comfy-bridge",
        parents=[shared],
        description="Submit and recover Comfy3D jobs from either host.",
    )
    subs = root.add_subparsers(dest="cmd", required=True)
    voice = subs.add_parser("voice", parents=[shared], help="save a reusable local character voice")
    create = voice.add_subparsers(dest="action", required=True).add_parser(
        "create", parents=[shared], help="save a supplied WAV or three selected speech takes offline",
        description="Save one character offline. Use a single speaker you have permission to use. "
                    "Keep supplied recordings intact. For a new recurring character, choose a neutral "
                    "take, then generate strong and soft lines separately from that same take. "
                    "Verify the words before saving. Target 8-13 seconds including two 100 ms gaps.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='comfy-bridge voice create ./voices/aria --from-takes neutral/take-02.wav strong/take-01.wav soft/take-03.wav\n'
               'comfy-bridge voice create ./voices/aria --reference take-01.wav --reference-text "안녕."\n'
               'comfy-bridge speech "다시 만났네." --profile ./voices/aria --submit-only',
    )
    create.add_argument("folder", help="new directory for voice.json, reference.wav and local sources.json")
    source = create.add_mutually_exclusive_group(required=True)
    source.add_argument("--reference", help="1-15 second integer PCM WAV up to 8 MiB, copied unchanged")
    source.add_argument("--from-takes", nargs=3, metavar=("NEUTRAL", "STRONG", "SOFT"),
                        help="three selected speech WAVs, each beside its receipt.json. "
                             "Language and words come from the receipts. No generation or ranking.")
    create.add_argument("--reference-text", help="required with --reference, 1 to 300 spoken characters, no [acting cues]")
    create.add_argument("--language", choices=LANGUAGES, help="language for --reference (default ko)")
    viewer = subs.add_parser(
        "gallery", parents=[shared], help="read-only, loopback-only results viewer"
    )
    viewer.add_argument(
        "--root",
        default="comfy-bridge-results",
        help="parent directory of fetched jobs",
    )
    viewer.add_argument(
        "--listen-port",
        type=integer(0, 65535),
        default=8785,
        help="0 chooses a free port",
    )
    viewer.add_argument(
        "--setup", action="store_true", help="install the pinned Three.js viewer once"
    )
    viewer.add_argument(
        "--archive", help="install viewer from the pinned Three.js tarball offline"
    )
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
        if cmd == "status":
            p.add_argument(
                "--wait",
                type=integer(0, 604800),
                default=0,
                metavar="SECONDS",
                help="poll on one connection until terminal or return the latest status at the deadline",
            )
        if cmd == "fetch":
            add_download(p)
    for task, spec in TASKS.items():
        p = subs.add_parser(
            task, parents=[shared], help=spec["model"] + " -> " + spec["output"]
        )
        add_inputs(p, task)
        p.add_argument(
            "--submit-only", action="store_true", help="return the job ID on acceptance"
        )
        p.add_argument("--request-id", help="unique 32-character lowercase hex ID")
        p.add_argument(
            "--gpu-wait",
            type=integer(0, 86400),
            default=0,
            help="seconds to retry a busy GPU during preparation only (default 0). "
                 "Worker assignment has a separate server limit. Submissions are never replayed.",
        )
        add_download(p, timeout=600)
    return root


def add_download(p, timeout=3600):
    p.add_argument(
        "--out",
        default="comfy-bridge-results",
        help="parent of the job-specific result folder",
    )
    p.add_argument(
        "--timeout",
        type=integer(0, 604800),
        default=timeout,
        help=f"job wait budget in seconds (default {timeout})",
    )


def run(args):
    if args.cmd == "voice":
        return create_profile(args)
    if args.cmd == "gallery":
        from .gallery import start

        return start(args)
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
    # Preserve the selected subcommand if parsing its arguments fails.
    args = argparse.Namespace()
    viewer = None
    try:
        parser().parse_args(argv, namespace=args)
        data = run(args)
        if args.cmd == "gallery" and not isinstance(data, dict):
            viewer = data
            data = {
                "url": "http://127.0.0.1:" + str(viewer.server_port) + "/",
                "read_only": True,
            }
        error = None
    except BridgeError as exc:
        error = exc
    except KeyboardInterrupt:
        error = BridgeError("INTERRUPTED", "Operation interrupted.", exit_code=130)
    except OSError:
        error = BridgeError(
            "LOCAL_IO",
            "Check the local files, directory permissions and free space.",
            exit_code=5,
        )
    except (ValueError, KeyError, TypeError, RecursionError):
        error = BridgeError("PROTOCOL_ERROR", "Invalid response or data.", exit_code=3)
    command = getattr(args, "cmd", None)
    if error:
        if error.code == "INVALID_INPUT" and not error.next_command:
            topic = "voice create" if command == "voice" and args.action == "create" else command
            error.next_command = (
                f"comfy-bridge {topic} --help"
                if topic
                else "comfy-bridge capabilities"
            )
        if command in TASKS and not getattr(args, "prompt_attempted", False):
            error.submitted = False
        data = {"id": error.job_id} if error.job_id else {}
        if error.submitted is not None:
            data["submitted"] = error.submitted
        data = data or None
    envelope = {
        "schema_version": 1,
        "ok": not error,
        "command": command,
        "data": data,
        "error": error.details() if error else None,
    }
    if __name__ == "__main__":
        for section in ("data", "error"):
            part = envelope[section]
            suggestion = part.get("next_command") if isinstance(part, dict) else None
            if isinstance(suggestion, str) and suggestion.startswith("comfy-bridge "):
                python = "python" if sys.platform == "win32" else "python3"
                part["next_command"] = (
                    python
                    + " -m comfy_bridge "
                    + suggestion.removeprefix("comfy-bridge ")
                )
    print(json.dumps(envelope, allow_nan=False, separators=(",", ":")), flush=True)
    if viewer:
        with viewer:
            try:
                viewer.serve_forever()
            except KeyboardInterrupt:
                pass
    return error.exit_code if error else 0


def entrypoint():
    for name in ("SIGHUP", "SIGTERM"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.default_int_handler)
    return main()


if __name__ == "__main__":
    sys.exit(entrypoint())
