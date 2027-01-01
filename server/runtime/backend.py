"""Comfy3D independent model workers. Only trusted, fixed entry points run."""

import contextlib
import functools
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import time
import uuid
from pathlib import Path

from gpu import LOCKS, ROOT, permitted, resolve

WEIGHTS = Path(os.environ.get("WEIGHTS", Path(__file__).resolve().parent / "weights"))
DATA = ROOT / "runs"
VENDOR = ROOT / "vendor"
MOD = ROOT / "modules"
TASK_RE = re.compile("[a-f0-9]{32}")
NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,140}")
INPUTS = DATA / "input"
OUT = DATA / "output" / "comfy3d"
WORK = DATA / "jobs"
POLICY_NAMES = {"trellis": "trellis", "kimodo": "kimodo", "rig": "local_rig", "segment": "local_parts"}
KINDS = ("trellis", "multiview", "kimodo", "gemx", "transition", "rig", "views", "segment", "speech")
FACE_PRESETS = {"preview": 6000, "low": 6000, "medium": 15000,
                "high": 30000, "max": 50000, "source": 300000}
TRELLIS_PRESETS = {"preview": (512, 1024), "low": (1024, 1024),
                   "medium": (1024, 1024), "high": (1024, 1024),
                   "max": (1024, 2048), "source": (1024, 4096)}
TEXTURE_DEFAULTS = {"texture_refs": "front", "texture_views": 6, "texture_tilt": -1, "texture_seam_correction": True, "texture_blend": "front"}
MULTIVIEW_ENGINE = "trellis"


def sha(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def read(p):
    return json.loads(p.read_text(encoding="utf-8"))


def write(p, data):
    tmp = p.with_suffix(".part")
    tmp.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")
    tmp.replace(p)
    return p


def valid_id(x):
    if not isinstance(x, str) or not TASK_RE.fullmatch(x):
        raise ValueError("Expected a 32-character Comfy3D job ID")
    return x


def publish_claim(receipt, ticket):
    """Publish the first status or release our newly created empty claim."""
    try:
        write(receipt, ticket)
    except OSError:
        # A failed first write (e.g. ENOSPC) must not look like a worker
        # that is just about to start. Never remove an existing status.
        try:
            receipt.with_suffix(".part").unlink(missing_ok=True)
            receipt.parent.rmdir()
        except OSError:
            pass
        raise


def interrupt_job(pending, jobs, message, *, stopped=False):
    """Claim a dropped ID or finalize a known dead worker's unfinished receipt."""
    receipt = jobs / valid_id(pending.stem) / "status.json"
    publish = write
    if receipt.is_file():
        data = read(receipt)
        if not stopped or data.get("status") != "running":
            pending.unlink(missing_ok=True)
            return
    elif pending.is_file():
        data = read(pending)
        try:
            # execute() claims the same directory before publishing its first status.
            receipt.parent.mkdir(parents=True)
            publish = publish_claim
        except FileExistsError:
            if not stopped:
                return
    else:
        return
    data.update(status="failed", error="Interrupted", error_message=message, finished=time.time())
    publish(receipt, data)
    pending.unlink(missing_ok=True)


def mesh_document(p):
    with p.open("rb") as f:
        if struct.unpack("<4sII", f.read(12)) != (b"glTF", 2, p.stat().st_size):
            raise ValueError("Invalid GLB header")
        n, tag = struct.unpack("<I4s", f.read(8))
        if tag != b"JSON" or n > 64 * 1024 * 1024:
            raise ValueError("Use a binary GLB with an embedded JSON chunk")
        d = json.loads(f.read(n))
    if not d.get("meshes"):
        raise ValueError("GLB contains no meshes")
    return d


def validate_mesh(p, local=True):
    d = mesh_document(p)
    if local:

        def walk(o):
            if isinstance(o, list):
                for v in o:
                    walk(v)
            elif isinstance(o, dict):
                for k, v in o.items():
                    if k.lower() == "uri" and not (isinstance(v, str) and v.startswith("data:")):
                        raise ValueError("Only self-contained GLB assets are accepted")
                    walk(v)

        walk(d)
    return {"meshes": len(d["meshes"]), "skins": len(d.get("skins", [])), "nodes": len(d.get("nodes", []))}


def rig_object_counts(source, output, weights):
    # Count instances, not mesh definitions or per-material primitives.
    def counts(path):
        nodes = [n for n in mesh_document(path)["nodes"] if "mesh" in n]
        return len(nodes), sum("skin" in n for n in nodes)

    inputs, bound = counts(source)
    outputs, skinned = counts(output)
    if not inputs or outputs != inputs or skinned != (bound if weights else inputs):
        raise ValueError(f"Rig object mismatch: {inputs} input, {outputs} output, {skinned} skinned")
    return {"input": inputs, "output": outputs, "skinned": skinned}


def input_file(name, allowed):
    if allowed == {".glb"} and isinstance(name, str) and TASK_RE.fullmatch(name):
        receipt = read(WORK / name / "status.json")
        if receipt["status"] != "completed" or receipt["task"] not in {"trellis", "segment"}:
            raise ValueError("Use a completed TRELLIS.2 or segmentation job ID")
        item = next(x for x in receipt["files"] if x["filename"].endswith(".glb"))
        p = OUT / name / item["filename"]
        if p.is_symlink() or p.resolve().parent != (OUT / name).resolve() or sha(p) != item["sha256"]:
            raise ValueError("Upstream GLB failed its integrity check")
        return p
    if not isinstance(name, str) or not FILE.fullmatch(name):
        raise ValueError("Use the file upload button or an ASCII input basename")
    p = INPUTS / name
    if (
        p.suffix.lower() not in allowed
        or p.is_symlink()
        or not p.is_file()
        or p.resolve().parent != INPUTS.resolve()
    ):
        raise ValueError("Upload a supported file to the ComfyUI input directory")
    if p.stat().st_size > 512 * 1024**2:
        raise ValueError("Upload exceeds the 512 MiB limit")
    return p


def check_parts(parts):
    if not isinstance(parts, list) or not 1 <= len(parts) <= 32:
        raise ValueError("Expected an array of 1 to 32 named parts")
    seen = set()
    for row in parts:
        if not isinstance(row, dict) or set(row) - {"name", "positive_points", "negative_points"}:
            raise ValueError("Invalid part properties")
        name = row.get("name", "")
        if not isinstance(name, str) or not NAME.fullmatch(name) or name.lower() in seen or name.lower() == "unclassified":
            raise ValueError("Use unique ASCII part names, excluding unclassified")
        seen.add(name.lower())
        for label in ("positive_points", "negative_points"):
            pts = row.get(label, [])
            if not isinstance(pts, list) or (not pts and label == "positive_points") or len(pts) > 64:
                raise ValueError("Invalid point count")
            for point in pts:
                if (
                    not isinstance(point, list)
                    or len(point) != 2
                    or any(type(v) != int or not 0 <= v < 1024 for v in point)
                ):
                    raise ValueError("Points must be integer pixels in the 1024 x 1024 view")
    return parts


def run(command, job, check, env=None, limit=2400):
    start = time.monotonic()
    with (job / "worker.log").open("ab") as log:
        p = subprocess.Popen(
            [str(x) for x in command],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            while p.poll() is None:
                check()
                if time.monotonic() - start > limit:
                    raise TimeoutError("Worker time limit reached")
                time.sleep(0.4)
            if p.returncode:
                raise RuntimeError(
                    f"Worker failed (exit {p.returncode}). Check runs/jobs/{job.name}/worker.log"
                )
        finally:
            if p.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(p.pid, signal.SIGTERM)
                try:
                    p.wait(10)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(p.pid, signal.SIGKILL)
                    p.wait()


@contextlib.contextmanager
def blender_slot(policy, check):
    integer(policy["max_parallel_blender"], 1, 1024)
    deadline = time.monotonic() + 180
    while True:
        if time.monotonic() >= deadline:
            raise TimeoutError("All Blender slots were busy for 180 seconds. Retry later.")
        for index in range(policy["max_parallel_blender"]):
            with (LOCKS / f"blender-{index}.lock").open("a+") as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                yield
                return
        check()
        time.sleep(2)


def blender(job, settings, policy, check):
    count = min(policy["threads"], policy["runtimes"]["blender"]["threads"])
    env = dict(
        os.environ,
        CUDA_VISIBLE_DEVICES="",
        ASSET_AUTO_BLENDER_CPU="1",
        LIBGL_ALWAYS_SOFTWARE="1",
        OMP_NUM_THREADS=str(count),
    )
    with blender_slot(policy, check):
        run(
            [
                VENDOR / "blender/blender",
                "--background",
                "--factory-startup",
                "--disable-autoexec",
                "--threads",
                count,
                "--python-exit-code",
                "1",
                "--python",
                ROOT / "parts_v2.py",
                "--",
                write(job / "blender.json", settings),
            ],
            job,
            check,
            env,
        )


def integer(v, lo, hi):
    if type(v) != int or not lo <= v <= hi:
        raise ValueError(f"Integer outside [{lo}, {hi}]")
    return v


def triangle_target(params):
    """A numeric target overrides the named preset without discarding the preset."""
    preset = params.get("quality", "high")
    if type(preset) is not str or preset not in FACE_PRESETS:
        raise ValueError("Unknown mesh quality preset")
    if "faces" in params:
        return integer(params["faces"], 1000, 300000)
    return FACE_PRESETS[preset]


def mesh_options(kind, params):
    """Each explicit option overrides only its corresponding preset field."""
    result = dict(params)
    if result.setdefault("texture", "auto") not in ("auto", "mv-adapter", "native", "ultratex"):
        raise ValueError("Unknown texture mode")
    for key, default in TEXTURE_DEFAULTS.items():
        result.setdefault(key, default)
    if result["texture_blend"] not in ("front", "legacy"):
        raise ValueError("texture_blend must be front or legacy")
    if type(result["texture_seam_correction"]) is not bool:
        raise ValueError("texture_seam_correction must be a boolean")
    if result["texture_refs"] not in ("front", "all"):
        raise ValueError("texture_refs must be front or all")
    if type(result["texture_views"]) is not int or result["texture_views"] not in (6, 10):
        raise ValueError("texture_views must be 6 or 10")
    if type(result["texture_tilt"]) is not int or not -1 <= result["texture_tilt"] <= 60:
        raise ValueError("texture_tilt must be -1 (auto) or an integer from 0 to 60 degrees")
    if result["texture"] != "ultratex":
        # The current UI submits -1, while previously saved workflows submit 0.
        if result["texture_refs"] != "front" or result["texture_views"] != 6 or result["texture_tilt"] > 0:
            raise ValueError("Custom references, view count and tilt require ultratex.")
    result["faces"] = triangle_target(params)
    res, atlas = TRELLIS_PRESETS[result.setdefault("quality", "high")]
    if kind == "trellis":
        result.setdefault("resolution", res)
        result.setdefault("atlas", atlas)
    else:
        engine = result.setdefault("engine", MULTIVIEW_ENGINE)
        if engine not in ("trellis", "pixal3d"):
            raise ValueError("Unknown multiview engine")
        result.setdefault("seed", 42)
        result.setdefault("fov", 20.0)
        result.setdefault("resolution", 1024 if engine == "pixal3d" else res)
        if "atlas" in params:
            raise ValueError("Multiview derives its atlas from the engine and resolution")
    if "max_size_mb" in result:
        from glb_budget import byte_limit
        byte_limit(result["max_size_mb"])
    return result


def mesh_budget(params, metrics, surface):
    target = triangle_target(params)
    source = "faces" if "faces" in params else "default"
    if "quality" in params and target == FACE_PRESETS[params["quality"]]:
        source = "quality"
    budget = {"target": target, "actual": metrics["triangles"],
              "explicit": "faces" in params or "quality" in params,
              "source": source}
    before = surface.get("pre_decimation_triangles")
    if before:
        budget.update(pre_decimation_triangles=before,
                      retained_fraction=round(metrics["triangles"] / before, 6))
    warnings = []
    if target <= FACE_PRESETS["low"]:
        warnings.append(f"Low triangle budget ({target}). Thin walls and narrow features can tear or disappear. "
                        "Inspect all sides and consider --quality medium or a higher --faces value.")
    review = metrics.get("surface_review", {})
    if review.get("needs_review"):
        warnings.append("Topology review recommended. "
                        f"Boundary edges: {review.get('boundary_edges', 0)}, "
                        f"non-manifold edges: {review.get('nonmanifold_edges', 0)}, "
                        f"inconsistent winding: {review.get('inconsistent_winding_edges', 0)}. "
                        "Openings can be intentional. These checks cannot rule out holes.")
    return budget, warnings


@functools.lru_cache(maxsize=1)
def workflow_version():
    """Content ID of installed worker code, independent of host and GPU settings."""
    h = hashlib.sha256()
    for name in ("extension.py", "backend.py", "advanced.py", "mesh_metrics.py",
                 "glb_budget.py", "mesh_simplify.mjs", "meshopt_simplifier.mjs",
                 "condition_front.py", "view_padding.py", "pixal_worker.py", "transition.py", "gem_export.py",
                 "modules/kimodo/infer.py", "modules/kimodo/guide.py", "deploy/kimodo-source.json",
                 "mv_worker.py", "mv_geo.py", "mv_front.py", "mv_seams.py", "vendor/mv-adapter/raster.cpp",
                 "vendor/mv-adapter/hashes.json", "vendor/mv-adapter/runtime.json",
                 "texture_pass.py", "ultratex_worker.py", "ultra_projection.py",
                 "ComfyUI/comfy_extras/nodes_ultratex.py",
                 "rig_v2.py", "weight_transfer.py", "vendor/SkinTokens/src/rig_package/parser/bpy.py",
                 "parts_v2.py", "native.py", "speech_worker.py", "speech_quality.py",
                 "vendor/zonos3-small/revision.txt", "vendor/zonos3-small/model_specs/zonos3_small.json",
                 "vendor/zonos3-small/weights.sha256",
                 "gear_shape.py", "shape_glb.py", "shape_parts.py",
                 "ComfyUI/comfy_extras/nodes_trellis2.py", "ComfyUI/comfy_extras/nodes_mesh_postprocess.py",
                 "ComfyUI/comfy_extras/nodes_images.py", "ComfyUI/comfy/bg_removal_model.py",
                 "vendor/trellis/trellis-cli", "vendor/trellis-mv/trellis-cli"):
        path = ROOT / name
        h.update((name + "=" + (sha(path) if path.is_file() else "absent") + "\n").encode())
    return "comfy3d-20270101.2+" + h.hexdigest()[:16]


def condition_views(job, engine, views, check):
    run([ROOT / ".venv/bin/python", ROOT / "condition_front.py", job, engine, *views],
        job, check, env=dict(os.environ, CUDA_VISIBLE_DEVICES=""))
    result = read(job / "conditioning.json")
    files = [job / ("conditioned-" + v + ".png") for v in views]
    for view, path in zip(views, files):
        if result["views"][view]["sha256"] != sha(path):
            raise ValueError("Conditioned image digest mismatch")
    return result, files


def acquire_lane(guard, kind, check, timeout=180):
    """Serialize speech with manual graphs on the same card. Return whether we waited."""
    access = fcntl.LOCK_EX if kind == "speech" else fcntl.LOCK_SH
    deadline = time.monotonic() + timeout
    waited = False
    while True:
        check()
        try:
            fcntl.flock(guard, access | fcntl.LOCK_NB)
            return waited
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"GPU lane still busy after {timeout} seconds. Retry later.") from None
            waited = True
            time.sleep(min(0.4, remaining))


def execute(kind, request_id, params, check=lambda: None):
    if kind not in KINDS:
        raise ValueError("Unknown action")
    lane_guard = None
    task = valid_id(request_id or uuid.uuid4().hex)
    job = WORK / task
    public = OUT / task
    ticket = {"id": task, "task": kind, "status": "running", "started": time.time(),
              "info": {"workflow_version": workflow_version()}}
    try:
        pending = read(DATA / "pending" / (task + ".json"))
        if (pending["task"] == kind and pending["id"] == task and
            0 < pending["submitted"] <= ticket["started"]):
            ticket["submitted"] = pending["submitted"]
    except (OSError, KeyError, TypeError, ValueError):
        pass  # Manual ComfyUI execution has no gateway reservation.
    job.mkdir(parents=True, exist_ok=False)
    publish_claim(job / "status.json", ticket)
    try:
        if os.environ.get("BRIDGE_WORKER_UUID"):
            from poolctl import worker_policy
            policy,uid,device=worker_policy(os.environ["BRIDGE_WORKER_UUID"])
            ticket["worker"]={"slot":device["label"],"name":device["model"],"lane":int(os.environ['BRIDGE_WORKER_LANE'])}
            write(job/"status.json",ticket)
        else:
            policy, uid, _ = resolve()
        if os.environ.get("CUDA_VISIBLE_DEVICES") != uid:
            raise RuntimeError("Active device differs from the allowed GPU. Retry after idle shutdown.")
        # Manual graphs can bypass pool.assign. Never overlap a voice session
        # with a second bridge job on the same physical card.
        if os.environ.get("BRIDGE_WORKER_UUID"):
            lane_guard = (LOCKS / (uid + ".speech.lock")).open("a")
            if acquire_lane(lane_guard, kind, check):
                # An unrelated application or the operator may have changed GPU availability.
                policy, uid, device = worker_policy(uid)
        engine = kind
        if kind=="transition":engine=params.get("engine",kind)
        if kind=="multiview":engine="trellis"
        runtime = policy.get("runtimes", {}).get(POLICY_NAMES.get(engine, engine), {})
        permitted(runtime.get("gpu", policy["gpu"]), uid)
        policy["threads"] = min(policy["threads"], runtime.get("threads", policy["threads"]))
        if engine == "kimodo" and runtime.get("text_encoder_device", "cuda") != "cuda":
            raise RuntimeError("Kimodo needs a GPU text encoder. Check the host policy.")
        check()
        if kind in ("trellis", "multiview"):
            requested = params
            params = mesh_options(kind, params)
        files, info = dispatch(kind, job, params, policy, check)
        info["workflow_version"] = ticket["info"]["workflow_version"]
        if kind in ("trellis", "multiview"):
            from texture_pass import apply_texture
            info["options"] = {k:v for k,v in params.items() if k not in ("front","back","left","right","file")}
            ticket["info"] = info
            apply_texture(files[0], info, params["texture"], policy, uid, check,
                          options={key: params[key] for key in TEXTURE_DEFAULTS})
        if kind in ("trellis","multiview","rig","segment"):
            from advanced import mesh_info
            fixed=job/"input.glb" if kind=="rig" and params.get("mode")=="weights" else None
            clean=kind=="trellis" or (kind=="multiview" and params.get("engine")=="trellis")
            metrics_path,metrics=mesh_info(job,files[0],check,fixed,clean)
            if metrics.get("cleanup",{}).get("applied") and "max_size_mb" not in params:
                files.append(job/"model-original.glb")
            if kind=="rig" and (metrics["skin_vertices"]==0 or metrics["unweighted"] or metrics["weights_outside_tolerance"]):
                raise ValueError("Output skin contains invalid or missing weights")
            if kind=="segment" and metrics["triangles"]!=read(job/"segment-report.json")["source_faces"]:
                raise ValueError("Exported GLB lost faces")
            files.append(metrics_path)
            info["mesh"]=metrics
            if kind in ("trellis", "multiview"):
                from glb_budget import fit_size, SizeBudgetError
                try:
                    budget, metrics = fit_size(files[0], metrics, params.get("max_size_mb"), check)
                except SizeBudgetError as error:
                    info["size_budget"] = error.budget
                    info["options"] = {k:v for k,v in params.items() if k not in ("front","back","left","right","file")}
                    info.setdefault("warnings", []).append(str(error))
                    ticket["info"] = info
                    raise
                info["size_budget"] = budget
                info["texture"]["final_atlas"] = budget["final_atlas"]
                info["mesh"] = metrics
                if budget["steps"]:
                    write(metrics_path, metrics)
                surface = info.setdefault("surface_processing", {})
                if budget["final_atlas"]:
                    surface["requested_uv_size"] = surface.get("uv_size", params.get("atlas"))
                    surface["uv_size"] = budget["final_atlas"]
                info["face_budget"], warnings = mesh_budget(requested, metrics, surface)
                if "textures" in budget["steps"]:
                    warnings.append("GLB size cap required texture re-encoding or downsampling. Inspect fine detail.")
                if "geometry" in budget["steps"]:
                    warnings.append("GLB size cap required additional UV-aware simplification. Inspect silhouettes and thin structures.")
                info.setdefault("warnings", []).extend(warnings)
        info["options"]={k:v for k,v in params.items() if k not in ("front","back","left","right","file","parts","reference","reference_text")}
        if kind=="transition" and params.get("engine")=="motionbricks":
            for unused in ("seconds","prompt","seed"):info["options"].pop(unused,None)
        if kind=="multiview" and params.get("engine")=="trellis":info["options"].pop("fov",None)
        if kind=="kimodo":
            for field in ("reference_frame", "at", "prepare", "recover"):
                if info["options"].get(field) == -1:
                    info["options"].pop(field)
            if info.get("guidance"):
                info["options"]["reference"] = info["guidance"]["source"]["id"]
            info['units']={"motion.bvh":"cm","motion.npz":"m","motion-data.json":"m",
                           "up_axis":"Y","bvh_to_meters":0.01}
        if isinstance(params.get("file"),str) and TASK_RE.fullmatch(params["file"]):
            info["source_id"]=params["file"]
        if kind == "segment":
            if info["engine"] == "cpu_shape":
                info["options"] = {"engine": "cpu_shape", "part": params.get("part", ""), "split": True}
            else:
                info["options"] = {k: params[k] for k in ("context_id", "view", "split") if k in params}
                info["options"]["parts"] = json.loads(params["parts"])
        check()
        if not files or any(not f.is_file() or f.stat().st_size == 0 for f in files):
            raise RuntimeError("Missing or empty output file")
        public.mkdir(parents=True, exist_ok=False)
        artifacts = []
        for p in files:
            if not FILE.fullmatch(p.name) or p.is_symlink():
                raise ValueError("Unexpected output name")
            target = public / p.name
            shutil.copyfile(p, target)
            if kind in ("trellis", "multiview") and p == files[0]:
                actual_size = target.stat().st_size
                if actual_size != budget["final_bytes"] or (budget["max_bytes"] and actual_size > budget["max_bytes"]):
                    raise RuntimeError("Published GLB byte count changed after verification")
            artifacts.append(
                {
                    "filename": p.name,
                    "subfolder": "comfy3d/" + task,
                    "type": "output",
                    "sha256": sha(target),
                    "bytes": target.stat().st_size,
                }
            )
        ticket.update(status="completed", files=artifacts, info=info, finished=time.time())
        write(job / "status.json", ticket)
        return ticket
    except BaseException as exc:
        detail = str(exc)[:480] if isinstance(exc, (ValueError, RuntimeError, TimeoutError)) else ""
        if isinstance(exc, FileNotFoundError):
            detail = "Source job or required input was not found."
        if type(exc).__name__ == "InterruptProcessingException":
            detail = "Cancelled from ComfyUI."
        ticket.update(
            status="failed",
            error=type(exc).__name__,
            error_message=detail or "See the private worker log.",
            finished=time.time(),
        )
        write(job / "status.json", ticket)
        raise
    finally:
        if lane_guard is not None:
            lane_guard.close()


def dispatch(kind, job, p, policy, check):
    if kind == "speech":
        from speech_worker import generate
        return generate(job, p, policy, check)
    import advanced
    info = {}
    threads = policy["threads"]
    if kind=="transition": return advanced.transition(job,p,policy,check)
    if kind=="multiview": return advanced.multiview(job,p,policy,check)
    if kind in ("rig","views"):
        f=advanced.mesh_source(kind,job,p)
        info["source_sha256"]=sha(f)
    if kind in ("trellis", "gemx"):
        allowed = {"trellis": {".png", ".jpg", ".jpeg", ".webp"}, "gemx": {".mp4", ".mov", ".mkv", ".webm"}}
        src = input_file(p["file"], allowed.get(kind, {".glb"}))
        f = job / ("input" + src.suffix.lower())
        shutil.copyfile(src, f)
        info["source_sha256"] = sha(f)
    if kind == "trellis":
        if p["resolution"] not in [512, 1024, 1536] or p["atlas"] not in [512, 1024, 2048, 4096]:
            raise ValueError("Unsupported resolution or atlas")
        # The newer executable supports a native QEM triangle target before UV baking.
        target = triangle_target(p)
        tv = VENDOR / "trellis-mv"
        from PIL import Image, ImageOps

        with Image.open(f, formats=["JPEG", "PNG", "WEBP"]) as picture:
            if picture.width * picture.height > 4096**2:
                raise ValueError("Input image exceeds 16 megapixels")
            f = job / "front.png"
            processed=ImageOps.exif_transpose(picture).convert("RGBA")
            processed.save(f)
            processed.thumbnail((480,480),Image.Resampling.LANCZOS)
            processed.save(job/"input-front.png")
        info["conditioning"], conditioned = condition_views(job, "trellis", ["front"], check)
        f = conditioned[0]
        run(
            [
                tv / "trellis-cli",
                f,
                job / "model.glb",
                "--models",
                WEIGHTS / "trellis-gguf",
                "--res",
                p["resolution"],
                "--atlas",
                p["atlas"],
                "--seed",
                integer(p["seed"], 0, 2147483647),
                "--require-gpu",
                "--gpu",
                0,
                "--threads",
                threads,
                "--webp",
                "off",
                "--faces", target,
            ],
            job,
            check,
            env=dict(os.environ, LD_LIBRARY_PATH=str(tv)),
        )
        info.update(validate_mesh(job / "model.glb"), engine="trellis.cpp")
        info["surface_processing"] = {"target_triangles": target, "simplification": "QEM",
                                     "build": tv.name, "uv_size": p["atlas"]}
        return [job / "model.glb",job/"input-front.png", *conditioned], info
    if kind == "kimodo":
        prompt = p["prompt"]
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 1200:
            raise ValueError("Provide a motion prompt (1 to 1200 characters)")
        q = {
            "prompt": prompt,
            "duration_seconds": float(p["seconds"]),
            "seed": integer(p["seed"], 0, 2147483647),
            "diffusion_steps": integer(p["steps"], 1, 100),
        }
        if not 1 <= q["duration_seconds"] <= 10:
            raise ValueError("Duration must be 1 to 10 seconds")
        from modules.kimodo.guide import prepare_reference
        from modules.kimodo.infer import installation
        guidance = prepare_reference(job, p, q["duration_seconds"])
        if guidance:
            q["guidance"] = guidance
        installed = installation(ROOT)
        spec = {
            "request": q,
            "installation": installed,
            "binding_sha256": hashlib.sha256(json.dumps([q, installed], sort_keys=True).encode()).hexdigest(),
        }
        k = VENDOR / "kimodo"
        run(
            [
                k / ".venv/bin/python",
                "-m", "modules.kimodo.infer",
                "--runtime",
                k,
                "--request",
                write(job / "request.json", spec),
            ],
            job,
            check,
        )
        meta = read(job / "kimodo-inference.json")
        if meta["binding_sha256"] != spec["binding_sha256"] or meta["installation"] != installed:
            raise ValueError("Kimodo job binding mismatch")
        motion = installed["models"]["motion"]
        info.update(frames=meta["frames"], fps=meta["fps"], engine=motion["repository"].split("/")[-1],
                    model_revision=motion["revision"], model_sha256=motion["sha256"],
                    motion_review=meta["motion_review"])
        if guidance:
            info["guidance"] = guidance
        return [job / name for name in ("motion.bvh", "motion.npz", "motion-data.json")], info
    if kind == "rig":
        if p.get("mode","auto") not in ("auto","weights") or type(p.get("postprocess",False))!=bool:
            raise ValueError("Invalid rig options")
        weights=p.get("mode")=="weights"
        predicted=job/("proposal.glb" if weights else "rigged.glb")
        with blender_slot(policy, check):
            run(
                [
                    ROOT / ".rig/bin/python",
                    ROOT / "rig_v2.py",
                    "--source-root",
                    VENDOR / "SkinTokens",
                    "--input",
                    f,
                    "--output",
                    predicted,
                    "--seed",
                    integer(p["seed"], 0, 2147483647),
                    "--num-beams",
                    integer(p["beams"], 1, 10),
                    *(["--weights-only"] if weights else []),
                    *(["--postprocess"] if p.get("postprocess",False) else []),
                ],
                job,
                check,
            )
        if weights:
            run([VENDOR/"kimodo/.venv/bin/python",ROOT/"weight_transfer.py",f,predicted,job/"rigged.glb"],
                job,check,env=dict(os.environ,CUDA_VISIBLE_DEVICES=""),limit=180)
        info.update(validate_mesh(job / "rigged.glb"),engine="SkinTokens",preserved_bind=weights)
        if not info["skins"]:
            raise ValueError("The result has no skin")
        info["rig_objects"] = rig_object_counts(f, job / "rigged.glb", weights)
        return [job / "rigged.glb"], info
    if kind == "gemx":
        if p["camera"] not in ("static", "background"):
            raise ValueError("Unsupported camera mode")
        check()
        probe = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-format_whitelist",
                "mov,matroska,webm",
                "-of",
                "json",
                "-show_entries",
                "stream=width,height:format=duration",
                "-select_streams",
                "v:0",
                f,
            ],
            capture_output=True,
            check=False,
            timeout=20,
            stdin=subprocess.DEVNULL,
        )
        streams = json.loads(probe.stdout).get("streams", []) if not probe.returncode else []
        if not streams or not all(streams[0].get(k, 0) > 0 for k in ("width", "height")):
            raise ValueError("Upload a valid local MP4, MOV, MKV or WebM video with a video stream.")
        check()
        cmd = [
            ROOT / ".gem/bin/gem-infer",
            "motion-video",
            "--task",
            "body",
            "--input",
            f,
            "--config",
            WEIGHTS / "gem/body_video_native77.yaml",
            "--device",
            "cuda",
            "--camera-mode",
            p["camera"],
            "--output",
            job / "motion.pt",
        ]
        if p.get("postprocess", True):
            cmd += ["--postprocess", "--soma-assets", WEIGHTS / "soma"]
        run(cmd, job, check)
        run([ROOT / ".gem/bin/python", ROOT / "gem_export.py", job], job, check, limit=180)
        info.update(read(job / "motion-info.json"))
        previews=[job/"motion-preview.json"] if (job/"motion-preview.json").is_file() else []
        return [job / "motion.npz", job / "motion-info.json", job / "motion.pt",*previews], info
    if kind == "views":
        context = job / "context"
        blender(
            job,
            {"action": "prepare", "source": str(f), "output": str(context), "resolution": 1024, "samples": 4},
            policy,
            check,
        )
        info.update(context_id=job.name, faces=read(context / "context.json")["faces"], view_size=1024)
        return [context / f"color_{i:04}.png" for i in range(12)], info
    if kind == "segment" and p.get("file"):
        if p.get("context_id") or p.get("view", 0) != 0 or str(p.get("parts", "")).strip() not in ("", "[]"):
            raise ValueError("Use a GLB or mesh ID alone for CPU shape, or leave file empty for GeoSAM2 prompts")
        source = advanced.mesh_source(kind, job, p)
        env = dict(os.environ, CUDA_VISIBLE_DEVICES="", OPENBLAS_NUM_THREADS="1",
                   OMP_NUM_THREADS=str(threads), MKL_NUM_THREADS="1")
        try:
            run([ROOT / ".venv/bin/python", ROOT / "shape_parts.py", job], job, check, env=env, limit=600)
        except RuntimeError:
            if (job / "shape-error.json").is_file():
                raise ValueError(read(job / "shape-error.json")["message"]) from None
            raise
        summary = read(job / "segment-report.json")
        exports = summary["exports"]
        if (not exports or summary["source_faces"] != summary["output_faces"] or
                sum(row["faces"] for row in exports.values()) != summary["source_faces"]):
            raise ValueError("Incomplete CPU part coverage")
        model = job / "generated.glb"
        files = [model, job / "face-labels.npy", job / "segment-report.json"]
        for index, (name, row) in enumerate(exports.items(), 1):
            if name != f"part_{index:02d}" or row["filename"] != f"part-{index:03d}.glb" or row["faces"] <= 0:
                raise ValueError("Invalid CPU part export")
            path = job / row["filename"]
            validate_mesh(path)
            files.append(path)
        info.update(source_sha256=sha(source), engine="cpu_shape", parts=exports,
                    review="pending", unclassified=0, shape=summary["shape"],
                    warnings=summary["warnings"], **validate_mesh(model))
        return files, info
    if kind == "segment":
        if p.get("part") or not p.get("context_id") or not p.get("parts") or "view" not in p:
            raise ValueError("Provide a static GLB for CPU shape or a completed views ID, view and points for GeoSAM2")
        origin = WORK / valid_id(p["context_id"])
        status = advanced.previous(p["context_id"],["views"])
        if status["task"] != "views" or status["status"] != "completed":
            raise ValueError("Provide a completed views job")
        context = origin / "context"
        parts = check_parts(json.loads(p["parts"]))
        view = integer(p["view"], 0, 11)
        s = status["info"]["source_sha256"]
        binding = hashlib.sha256(json.dumps([s, view, parts], sort_keys=True).encode()).hexdigest()
        parts_env = VENDOR / "local-parts"
        req = {
            "source_sha256": s,
            "binding_sha256": binding,
            "context": str(context),
            "output": str(job),
            "parts": parts,
            "view": view,
            "code": str(parts_env / "GeoSAM2"),
            "checkpoint": str(WEIGHTS / "geosam2.pt"),
        }
        run(
            [
                parts_env / ".venv/bin/python",
                MOD / "parts/local_parts_inference_worker.py",
                write(job / "request.json", req),
            ],
            job,
            check,
        )
        report = read(job / "inference-report.json")
        names = {str(a["id"]): a["name"] for a in report["parts"] if a["faces"]}
        if not names:
            raise ValueError("No faces matched. Review the prompts and input view.")
        blender(
            job,
            {
                "action": "segment",
                "context": str(context),
                "output": str(job),
                "names": names,
                "split":p.get("split",False),
                "face_labels": str(job / "face-labels.npy"),
            },
            policy,
            check,
        )
        summary = read(job / "segment-report.json")
        if summary["source_faces"] != summary["output_faces"]:
            raise ValueError("Incomplete source face coverage")
        extra=[]
        for value in summary.get("exports",{}).values():
            path=job/value["filename"]
            validate_mesh(path)
            extra.append(path)
        if extra and sum(row["faces"] for row in summary["exports"].values())!=summary["source_faces"]:
            raise ValueError("Part coverage mismatch")
        info.update(
            source_sha256=s,engine="GeoSAM2",parts=summary.get("exports",{}),
            review="pending",
            unclassified=summary["unclassified_faces"],
            **validate_mesh(job / "generated.glb"),
        )
        return [
            job / "generated.glb",
            job / "face-labels.npy",
            job / "segment-report.json",
            job / "inference-report.json",
            *sorted(job.glob("mask-preview-*.png")),
            *extra,
        ], info
    raise ValueError("Unsupported task")
