"""Loopback-only HTTP gateway for a single user's ComfyUI instance."""

import asyncio
import contextlib
import json
import os
import signal
import socket
import subprocess
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from aiohttp import WSMsgType, web
from backend import FILE, OUT, TASK_RE, WORK, interrupt_job, read, valid_id, write
from gpu import ROOT, configure, lease, resolve, selection_lock
from pool import SpeechCapacityBusy, SpeechCapacityUnavailable, pool
from yarl import URL

HOST = "127.0.0.1"
PORT = 8188
BACKEND = 18188
ORIGIN = f"http://{HOST}:{BACKEND}"
IDLE = 180
ROOT_DIR = ROOT / "runs"
LOG = ROOT / "logs/comfy.log"
PENDING = ROOT_DIR / "pending"
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}
HOP = {
    "connection",
    "proxy-connection",
    "keep-alive",
    "upgrade",
    "te",
    "trailer",
    "transfer-encoding",
    "proxy-authenticate",
    "proxy-authorization",
    "expect",
}
PASSIVE = {"/queue", "/prompt", "/system_stats", "/history", "/jobs", "/features", "/stats"}
proc = guard = session = None
clients = 0
forwarding = set()
last = 0
mutex = asyncio.Lock()
bridges = set()
transition = False


def mounts():
    from storage import verify_storage
    verify_storage(ROOT)


def service_dir():
    path = Path("/proc/self/cgroup").read_text().strip().split("::", 1)[-1]
    if not path.endswith("/comfy-3d.service"):
        raise RuntimeError("Run as the dedicated comfy-3d.service user unit")
    return Path("/sys/fs/cgroup") / path.lstrip("/")


def other_processes():
    me = os.getpid()
    return {int(x) for x in (service_dir() / "cgroup.procs").read_text().split() if int(x) != me}


async def drain_workers():
    # Includes detached model workers and Blender children, even on a native crash.
    # A pidfd plus the second membership check prevents signalling reused PIDs.
    end = time.monotonic() + 6
    warned = False
    while pids := other_processes():
        expired = time.monotonic() >= end
        if expired and not warned:
            print("Force-stopping remaining Comfy3D processes", flush=True)
            warned = True
        for pid in pids:
            with contextlib.suppress(ProcessLookupError, FileNotFoundError):
                fd = os.pidfd_open(pid)
                try:
                    if pid in other_processes():
                        signal.pidfd_send_signal(fd, signal.SIGKILL if expired else signal.SIGTERM)
                finally:
                    os.close(fd)
        await asyncio.sleep(0.2)


def interrupted():
    for path in WORK.glob("*/status.json"):
        if not TASK_RE.fullmatch(path.parent.name):
            continue
        data = read(path)
        if data.get("status") == "running":
            data.update(
                status="failed",
                error="Interrupted",
                error_message="ComfyUI stopped during execution.",
                finished=time.time(),
            )
            write(path, data)
    for path in PENDING.glob("*.json"):
        if TASK_RE.fullmatch(path.stem):
            interrupt_job(path, WORK, "ComfyUI stopped before the queued job started.", stopped=True)


def fail_pending(path, message):
    interrupt_job(path, WORK, message)


async def queue_data():
    async with session.get(ORIGIN + "/queue", timeout=aiohttp.ClientTimeout(total=5)) as resp:
        resp.raise_for_status()
        return await resp.json()


async def stop():
    global proc, guard, transition
    transition = True
    try:
        await pool.shutdown()
        if proc and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), 13)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
        proc = None
        if guard is not None:
            await drain_workers()
            guard.close()
            guard = None
            print("Device lease released", flush=True)
            interrupted()
    finally:
        transition = False


async def ready():
    global proc, guard, last
    async with mutex:
        if proc:
            dead = proc.returncode is not None
            if not dead and not pool.changed():
                return
            # On primary failure, requests waiting at this mutex must not
            # prevent recovery. Healthy siblings and in-flight posts still do.
            if (not dead and clients > 1) or forwarding or pool.route_lock.locked():
                raise BlockingIOError("Finishing active jobs")
            q=await pool.queues(session)
            if q['queue_pending'] or q['queue_running'] or any(l['ids'] for l in pool.lanes):
                raise BlockingIOError("Finishing active jobs")
        await stop()
        mounts()
        with contextlib.ExitStack() as stack:
            first=pool.setup(stack)
            name=first["slot"]
            with socket.socket() as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind((HOST, BACKEND))
            guard = stack.pop_all()
        print("Starting ComfyUI on", name, flush=True)
        try:
            cmd = [
                ROOT / ".venv/bin/python",
                "-u",
                ROOT / "ComfyUI/main.py",
                "--listen",
                HOST,
                "--port",
                str(BACKEND),
                "--disable-auto-launch",
                "--offline",
                "--disable-smart-memory",
                "--cache-none",
                "--max-upload-size",
                "512",
                "--input-directory",
                ROOT_DIR / "input",
                "--output-directory",
                ROOT_DIR / "output",
                "--user-directory",
                ROOT_DIR / "user",
                "--temp-directory",
                os.environ["TMPDIR"] + "/comfy-temp",
                "--models-directory",
                os.environ["WEIGHTS"] + "/native",
            ]
            with LOG.open("ab") as log:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=ROOT / "ComfyUI",
                    env=pool.env(first),
                    stdout=log,
                    stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True,
                )
            first["proc"]=proc
            for _ in range(300):
                if proc.returncode is not None:
                    raise RuntimeError("ComfyUI startup failed, see logs/comfy.log")
                try:
                    await queue_data()
                    break
                except (OSError, aiohttp.ClientError, TimeoutError):
                    await asyncio.sleep(0.4)
            else:
                raise TimeoutError("ComfyUI startup took longer than 120 seconds")
            last = time.monotonic()
            for link in tuple(bridges):
                try:
                    await link.attach()
                except (aiohttp.ClientError, OSError, TimeoutError):
                    await link.client.close()
        except BaseException:
            await stop()
            raise


def trusted(request):
    try:
        host = urlsplit("//" + request.headers["Host"])
        if (
            host.hostname not in ALLOWED_HOSTS
            or host.username is not None
            or host.path
            or host.query
            or host.fragment
            or not host.port
        ):
            return False
        origin = request.headers.get("Origin")
        if origin:
            url = urlsplit(origin)
            if url.scheme != "http" or url.netloc.lower() != host.netloc.lower():
                return False
        return request.headers.get("Sec-Fetch-Site") != "cross-site"
    except (ValueError, KeyError):
        return False


class Bridge:
    """Keep the browser's WebSocket and client ID while the model server sleeps."""

    def __init__(self, request):
        self.client = web.WebSocketResponse(max_msg_size=32 * 1024 * 1024)
        self.upstream = None
        self.task = None
        self.params = dict(request.query)
        self.features = None

    async def attach(self):
        if self.client.closed:
            return
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.upstream:
            await self.upstream.close()
        self.upstream = await session.ws_connect(ORIGIN + "/ws", params=self.params, max_msg_size=0)
        if self.features is not None:
            await self.upstream.send_str(self.features)
        self.task = asyncio.create_task(self.output(self.upstream))

    async def output(self, upstream):
        try:
            async for message in upstream:
                if message.type == WSMsgType.TEXT:
                    with contextlib.suppress(ValueError, KeyError, TypeError):
                        data = json.loads(message.data)
                        if data["type"] == "status" and data["data"].get("sid"):
                            self.params["clientId"] = data["data"]["sid"]
                    await self.client.send_str(message.data)
                elif message.type == WSMsgType.BINARY:
                    await self.client.send_bytes(message.data)
        except (OSError, aiohttp.ClientError):
            pass

    async def serve(self, request):
        await self.client.prepare(request)
        bridges.add(self)
        try:
            async with mutex:
                if proc and proc.returncode is None:
                    await self.attach()
                else:
                    self.params.setdefault("clientId", uuid.uuid4().hex)
                    await self.client.send_json(
                        {
                            "type": "status",
                            "data": {
                                "sid": self.params["clientId"],
                                "status": {"exec_info": {"queue_remaining": 0}},
                            },
                        }
                    )
            async for message in self.client:
                if message.type == WSMsgType.TEXT:
                    with contextlib.suppress(ValueError, AttributeError):
                        if json.loads(message.data).get("type") == "feature_flags":
                            self.features = message.data
                    if self.upstream and not self.upstream.closed:
                        await self.upstream.send_str(message.data)
                elif message.type == WSMsgType.BINARY and self.upstream and not self.upstream.closed:
                    await self.upstream.send_bytes(message.data)
        except (OSError, aiohttp.ClientError):
            pass
        finally:
            bridges.discard(self)
            if self.task:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
            if self.upstream:
                await self.upstream.close()
        return self.client


def local_result(request, path):
    if request.method not in {"GET", "HEAD"}:
        return None
    if path.startswith("/comfy3d/jobs/"):
        try:
            rid = valid_id(path.split("/comfy3d/jobs/", 1)[1])
            receipt = WORK / rid / "status.json"
            data = read(receipt if receipt.is_file() else PENDING / (rid + ".json"))
        except (FileNotFoundError, ValueError):
            raise web.HTTPNotFound()
        return web.json_response(data, headers={"Cache-Control": "no-store"})
    q = request.query
    if path == "/view" and q.get("type") == "output" and q.get("subfolder", "").startswith("comfy3d/"):
        try:
            rid = valid_id(q["subfolder"][8:])
            name = q["filename"]
            data = read(WORK / rid / "status.json")
            dest = OUT / rid / name
            if (
                data["status"] != "completed"
                or not FILE.fullmatch(name)
                or not any(x["filename"] == name for x in data["files"])
                or dest.is_symlink()
                or dest.resolve().parent != (OUT / rid).resolve()
                or not dest.is_file()
            ):
                raise ValueError()
        except (KeyError, ValueError, FileNotFoundError):
            raise web.HTTPNotFound()
        return web.FileResponse(
            dest, headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
        )
    return None


def reserve(graph):
    """Record queued requests for the explicit, single-node job protocol."""
    if not isinstance(graph, dict) or len(graph) != 1:
        return None
    node = next(iter(graph.values()))
    if not isinstance(node, dict) or not str(node.get("class_type", "")).startswith("Comfy3D_"):
        return None
    rid = node.get("inputs", {}).get("request_id")
    if not rid or not isinstance(rid, str):
        return None
    if not TASK_RE.fullmatch(rid):
        raise web.HTTPBadRequest(text="Invalid request ID")
    path = PENDING / (rid + ".json")
    if path.exists() or (WORK / rid).exists():
        raise web.HTTPConflict(text="This job ID is already registered. Use status or fetch.")
    write(path, {"id": rid, "task": node["class_type"][8:], "status": "queued", "submitted": time.time()})
    return path


async def assign_worker(rid, task, wait_seconds=24):
    # Only retry before reservation, outside the pool lock. Never replay a POST.
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            return await pool.assign(rid, session, task)
        except SpeechCapacityBusy:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            await asyncio.sleep(min(1, remaining))


async def proxy(request, path):
    headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP}
    headers["Accept-Encoding"] = "identity"
    data = request.content if request.can_read_body else None
    pending = None
    if request.method == "POST" and path == "/prompt":
        if request.content_length and request.content_length > 16 * 1024**2:
            raise web.HTTPRequestEntityTooLarge(max_size=16 * 1024**2, actual_size=request.content_length)
        data = await request.read()
        try:
            body = json.loads(data)
            pending = reserve(body.get("prompt"))
        except (ValueError, AttributeError):
            raise web.HTTPBadRequest(text="Invalid prompt")
    if pending is None:
        return await forward(request, headers, data, None)
    # Keep this ID protected from reserve() through assignment and the entire
    # upstream exchange, even if it outlasts the queue grace period.
    forwarding.add(pending.stem)
    try:
        return await forward(request, headers, data, pending)
    finally:
        forwarding.discard(pending.stem)


async def forward(request, headers, data, pending):
    origin=ORIGIN
    if pending:
        try:
            origin=await assign_worker(pending.stem,read(pending)["task"])
        except (SpeechCapacityBusy, SpeechCapacityUnavailable) as exc:
            fail_pending(pending, str(exc))
            raise web.HTTPServiceUnavailable(text=str(exc))
        except (OSError,ValueError,RuntimeError,TimeoutError,aiohttp.ClientError) as exc:
            print("Worker selection failed:",type(exc).__name__,str(exc)[:140],flush=True)
            fail_pending(pending,"Assigned worker unavailable. Check GPU settings.")
            raise web.HTTPServiceUnavailable(text="Worker unavailable. Check job status.")
    url = URL(origin + request.raw_path, encoded=True)
    async with session.request(
        request.method, url, headers=headers, data=data, allow_redirects=False
    ) as resp:
        # Only an explicit client error rejects a prompt. A 5xx response can arrive
        # after enqueueing. Keep the ID queryable until queue reconciliation.
        if pending and 400 <= resp.status < 500:
            pending.unlink(missing_ok=True)
        out = web.StreamResponse(status=resp.status)
        for key, val in resp.headers.items():
            if key.lower() not in HOP:
                out.headers.add(key, val)
        await out.prepare(request)
        async for block in resp.content.iter_chunked(256 * 1024):
            await out.write(block)
        await out.write_eof()
        return out


async def handler(request):
    global clients, last
    if not trusted(request) or not request.raw_path.startswith("/") or request.raw_path.startswith("//"):
        raise web.HTTPForbidden()
    path = request.path[4:] if request.path.startswith("/api/") else request.path
    result = local_result(request, path)
    if result is not None:
        return result
    if path == "/ws":
        return await Bridge(request).serve(request)
    if path == "/comfy3d/health":
        return web.json_response(
            {
                "service": "Comfy3D",
                "backend": bool(proc and proc.returncode is None),
                "idle_seconds": IDLE,
                "websockets": len(bridges),
            }
        )
    passive = request.method in {"GET", "HEAD"} and (
        path in PASSIVE or path.startswith(("/jobs/", "/history/", "/logs/", "/monitor/"))
    )
    explicit = request.headers.get("X-Comfy3D-Wake") == "1"
    if passive and not explicit and (transition or not proc or proc.returncode is not None):
        if path == "/queue":
            return web.json_response({"queue_running": [], "queue_pending": []})
        if path == "/prompt":
            return web.json_response({"exec_info": {"queue_remaining": 0}})
        if path == "/history" or path.startswith("/history/"):
            return web.json_response({})
        if path == "/jobs":
            return web.json_response(
                {"jobs": [], "pagination": {"total": 0, "limit": 100, "offset": 0, "has_more": False}}
            )
        if path != "/system_stats" or bridges:
            raise web.HTTPServiceUnavailable(text="ComfyUI sleeping")
    clients += 1
    try:
        try:
            await ready()
        except Exception as ex:
            message = (
                "GPU busy. Retry later."
                if isinstance(ex, BlockingIOError)
                else "ComfyUI unavailable. See service logs."
            )
            print("Start deferred:", type(ex).__name__, flush=True)
            raise web.HTTPServiceUnavailable(text=message, headers={"Retry-After": "5"})
        return await proxy(request, path)
    except (aiohttp.ClientError, TimeoutError, ConnectionError):
        raise web.HTTPBadGateway(text="ComfyUI connection closed. Check the job ID before retrying.")
    finally:
        clients -= 1
        if not passive or explicit:
            last = time.monotonic()


def queued_requests(queue):
    """Read ComfyUI graph IDs from a complete snapshot, or defer on unknown shapes."""
    ids = set()
    for key in ("queue_running", "queue_pending"):
        for item in queue[key]:
            # Pool.queues also uses a sentinel while a worker is starting.
            if not isinstance(item, (list, tuple)) or len(item) < 3 or not isinstance(item[2], dict):
                return None
            for node in item[2].values():
                if not isinstance(node, dict) or not isinstance(node.get("class_type"), str):
                    return None
                if node["class_type"].startswith("Comfy3D_"):
                    inputs = node.get("inputs")
                    if not isinstance(inputs, dict):
                        return None
                    rid = inputs.get("request_id", "")
                    if not isinstance(rid, str):
                        return None
                    if rid:
                        ids.add(rid)
    return ids


def reconcile(queue, previous, protected):
    """Require two complete observations after a grace period before claiming a lost ID."""
    active = queued_requests(queue)
    missing = set()
    for path in PENDING.glob("*.json"):
        if not TASK_RE.fullmatch(path.stem):
            continue
        if (WORK / path.stem / "status.json").is_file():
            path.unlink(missing_ok=True)
        elif (active is not None and path.stem not in active and path.stem not in protected
              and time.time() - path.stat().st_mtime > 5):
            if path.stem in previous:
                fail_pending(path, "The job was cancelled or left the queue before starting.")
            else:
                missing.add(path.stem)
    if previous:
        pool.tidy()
    return missing


async def reap():
    global last
    unresponsive_since = None
    missing = set()
    while True:
        await asyncio.sleep(5)
        async with mutex:
            try:
                if not proc:
                    unresponsive_since = None
                    missing.clear()
                    continue
                protected = forwarding.copy()
                queue = await pool.queues(session)
                unresponsive_since = None
                # A busy or waiting HTTP client must not prevent recovery on
                # another lane. Exclude submissions on either side of the poll.
                missing = reconcile(queue, missing, protected | forwarding)
                if queue["queue_running"] or queue["queue_pending"]:
                    last = time.monotonic()
                    continue
                dead = proc.returncode is not None
                if missing or forwarding or pool.route_lock.locked():
                    continue
                if dead and not any(lane["ids"] for lane in pool.lanes):
                    await stop()
                elif not dead and not clients and (time.monotonic() - last > IDLE or pool.changed()):
                    await stop()
            except (ValueError, OSError, KeyError, aiohttp.ClientError) as exc:
                missing.clear()
                if unresponsive_since is None:
                    print("Queue health check failed:", type(exc).__name__, flush=True)
                    unresponsive_since = time.monotonic()
                elif time.monotonic() - unresponsive_since > 2700 and not clients:
                    print("ComfyUI queue unresponsive for 45 minutes. Recovering.", flush=True)
                    await stop()
                    unresponsive_since = None


async def lifecycle(app):
    global session
    mounts()
    service_dir()
    PENDING.mkdir(exist_ok=True, parents=True)
    interrupted()
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=180)
    async with aiohttp.ClientSession(
        timeout=timeout, auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar(), trust_env=False
    ) as session:
        task = asyncio.create_task(reap())
        print(f"Ready on loopback {PORT}. GPU selection is checked on demand.", flush=True)
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            async with mutex:
                await stop()


async def disconnect(app):
    await asyncio.gather(*(x.client.close(code=1001) for x in tuple(bridges)), return_exceptions=True)


if __name__ == "__main__":
    app = web.Application(client_max_size=16 * 1024**2)
    app.router.add_route("*", "/{path:.*}", handler)
    app.cleanup_ctx.append(lifecycle)
    app.on_shutdown.append(disconnect)
    web.run_app(app, host=HOST, port=PORT, access_log=None, print=None, shutdown_timeout=4)
