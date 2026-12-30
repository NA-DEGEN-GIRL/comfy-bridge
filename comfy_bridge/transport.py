"""One loopback session per command. Only prepare() may wake ComfyUI."""

import http.client
import io
import json
import math
import re
import socket
import subprocess
import time
import uuid
from contextlib import ExitStack, contextmanager
from urllib.parse import urlencode

from . import BridgeError, check_id

LOOPBACK = "127.0.0.1"
NETWORK_ERRORS = (OSError, http.client.HTTPException)


def unavailable():
    return BridgeError(
        "CONNECTION_FAILED",
        "Gateway connection failed or timed out.",
        exit_code=3,
        retry=True,
        next_command="comfy-bridge doctor",
    )


def tunnel_error():
    return BridgeError(
        "TUNNEL_FAILED",
        "Cannot forward the gateway. Check OpenSSH, host keys and the SSH alias.",
        exit_code=3,
        retry=True,
        next_command="comfy-bridge doctor",
    )


@contextmanager
def tunnel(cfg):
    with socket.socket() as sock:
        sock.bind((LOOPBACK, 0))
        port = sock.getsockname()[1]
    cmd = [
        "ssh",
        "-NT",
        "-o",
        "BatchMode=yes",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ClearAllForwardings=no",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=3",
        "-o",
        "ControlPath=none",
        "-o",
        "StrictHostKeyChecking=yes",
        "-L",
        f"{LOOPBACK}:{port}:{LOOPBACK}:{cfg.port}",
        cfg.host,
    ]
    try:
        process = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        raise tunnel_error() from None
    try:
        deadline = time.monotonic() + 15
        while process.poll() is None and time.monotonic() < deadline:
            try:
                with socket.create_connection((LOOPBACK, port), 0.25):
                    pass
            except OSError:
                time.sleep(0.1)
                continue
            if process.poll() is None:
                yield port
                return
            break
        raise tunnel_error()
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(4)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


@contextmanager
def connect(cfg):
    if cfg.transport == "direct":
        yield Client(cfg.port)
    elif cfg.transport == "ssh":
        with ExitStack() as active:

            def forward():
                active.close()
                return active.enter_context(tunnel(cfg))

            yield Client(forward(), forward)
    else:
        raise BridgeError("INVALID_CONFIG", "An explicit transport is required.")


def protocol_error(message="Invalid gateway response."):
    return BridgeError("PROTOCOL_ERROR", message, exit_code=3)


def finite_number(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Invalid JSON number")
    return value


def rejection_code(body):
    # Report only a machine error type. Bodies can include user inputs or server paths.
    try:
        code = json.loads(body)["error"]["type"]
        if isinstance(code, str) and re.fullmatch(r"[a-zA-Z0-9_]{1,80}", code):
            return " " + code
    except (KeyError, ValueError, TypeError, RecursionError):
        pass
    return ""


def decode(response):
    body = response.read(4 * 1024**2 + 1)
    if response.status == 404:
        raise BridgeError("NOT_FOUND", "Gateway resource was not found.", exit_code=4)
    if response.status == 409:
        raise BridgeError("JOB_EXISTS", "The job ID has already been registered.", exit_code=4)
    if response.status == 503:
        busy = b"busy" in body.lower()
        raise BridgeError(
            "GPU_BUSY" if busy else "SERVICE_UNAVAILABLE",
            "The selected GPU is busy." if busy else "The backend is unavailable.",
            exit_code=3,
            retry=True,
        )
    if response.status != 200:
        raise BridgeError(
            "REQUEST_REJECTED" if 400 <= response.status < 500 else "HTTP_ERROR",
            f"Gateway returned HTTP {response.status}." + rejection_code(body),
            exit_code=3,
        )
    if len(body) > 4 * 1024**2:
        raise protocol_error("JSON response is too large.")
    try:
        value = json.loads(body, parse_float=finite_number, parse_constant=finite_number)
    except (ValueError, RecursionError):
        raise protocol_error() from None
    if not isinstance(value, dict):
        raise protocol_error()
    return value


class Client:
    def __init__(self, port, forward=None):
        self.port = port
        self.forward = forward

    def reconnect(self):
        if self.forward:
            self.port = self.forward()
        self.health()

    @contextmanager
    def connection(self, timeout=160):
        c = http.client.HTTPConnection(LOOPBACK, self.port, timeout=timeout)
        try:
            yield c
        finally:
            c.close()

    def api(self, path, body=None, *, wake=False, timeout=160):
        headers = {"Accept": "application/json"}
        if wake:
            headers["X-Comfy3D-Wake"] = "1"
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, allow_nan=False).encode()
        try:
            with self.connection(timeout) as c:
                c.request("GET" if body is None else "POST", "/api/" + path, data, headers)
                return decode(c.getresponse())
        except NETWORK_ERRORS:
            raise unavailable() from None

    def health(self):
        try:
            value = self.api("comfy3d/health", timeout=12)
        except BridgeError as exc:
            if exc.code not in {"NOT_FOUND", "PROTOCOL_ERROR", "REQUEST_REJECTED"}:
                raise
            value = {}
        # The current gateway has no build/version field. Check its identifying contract.
        idle = value.get("idle_seconds")
        if (
            value.get("service") != "Comfy3D"
            or type(value.get("backend")) is not bool
            or "idle_seconds" not in value
            or (idle is not None and (type(idle) not in (int, float) or idle < 0))
        ):
            raise BridgeError(
                "GATEWAY_MISMATCH",
                "This port does not identify a compatible Comfy3D gateway.",
                exit_code=3,
            )
        return {key: value[key] for key in ("service", "backend", "idle_seconds")}

    def prepare(self, task, gpu_wait):
        deadline = time.monotonic() + gpu_wait
        while True:
            try:
                self.api("system_stats", wake=True)
                node = "Comfy3D_" + task
                info = self.api("object_info/" + node)
                if node not in info:
                    raise BridgeError("NODE_MISSING", "Worker is missing " + node, exit_code=3)
                return info[node]
            except BridgeError as exc:
                remaining = deadline - time.monotonic()
                if exc.code != "GPU_BUSY" or remaining <= 0:
                    raise
                time.sleep(min(5, remaining))

    def upload(self, path):
        # A voice profile supplies its verified WAV snapshot. Other files stream from disk.
        snapshot = isinstance(path, bytes)
        size = len(path) if snapshot else path.stat().st_size
        name = uuid.uuid4().hex + (".wav" if snapshot else path.suffix.lower())
        boundary = uuid.uuid4().hex
        start = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        end = f"\r\n--{boundary}--\r\n".encode()
        try:
            with self.connection() as c, (io.BytesIO(path) if snapshot else path.open("rb")) as source:
                c.putrequest("POST", "/api/upload/image")
                c.putheader("Content-Type", "multipart/form-data; boundary=" + boundary)
                c.putheader("Content-Length", str(len(start) + size + len(end)))
                c.endheaders()
                c.send(start)
                c.send(source)
                c.send(end)
                value = decode(c.getresponse())
        except NETWORK_ERRORS:
            raise unavailable() from None
        if value.get("name") != name or value.get("subfolder"):
            raise protocol_error("Unexpected upload response.")
        return name

    def submit(self, task, params, rid):
        graph = {
            "1": {"class_type": "Comfy3D_" + task, "inputs": dict(params, request_id=check_id(rid))}
        }
        value = self.api("prompt", {"client_id": uuid.uuid4().hex, "prompt": graph})
        pid = value.get("prompt_id")
        if not isinstance(pid, str) or not pid:
            raise protocol_error("No prompt ID returned.")
        return pid

    def lookup(self, rid):
        value = self.api("comfy3d/jobs/" + check_id(rid), timeout=20)
        if value.get("id") != rid or value.get("status") not in (
            "queued",
            "running",
            "completed",
            "failed",
        ):
            raise protocol_error("Job identity or status does not match the request.")
        return value

    @contextmanager
    def artifact(self, entry):
        query = urlencode({key: entry[key] for key in ("filename", "subfolder", "type")})
        with self.connection() as c:
            try:
                c.request("GET", "/api/view?" + query)
                response = c.getresponse()
            except NETWORK_ERRORS:
                raise unavailable() from None
            if response.status != 200:
                raise BridgeError(
                    "DOWNLOAD_FAILED",
                    f"Download returned HTTP {response.status}.",
                    exit_code=3,
                    retry=response.status >= 500,
                )
            yield response
