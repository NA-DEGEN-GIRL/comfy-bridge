"""Paint one worker-generated GLB without changing geometry, UVs or node transforms."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from backend import ROOT, TEXTURE_DEFAULTS, read, run, sha, validate_mesh
from gpu import permitted
from glb_budget import _pack, _parts


def installation_default():
    try:
        choice = (ROOT / ".private/texture-default").read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        return "mv-adapter"
    if choice not in ("mv-adapter", "native"):
        raise ValueError("Invalid server texture default. Expected native or mv-adapter. UltraTex requires an explicit request.")
    return choice


def reference(job, conditioning, view="front"):
    if view not in ("front", "left", "back", "right"):
        raise ValueError("Unknown texture direction")
    hashes = conditioning.get("texture_reference_hashes", {})
    if view in hashes:
        path = job / ("texture-" + view + ".png")
        expected = hashes[view]
    elif view == "front" and "texture_reference_sha256" in conditioning:
        path = job / "texture-front.png"
        expected = conditioning["texture_reference_sha256"]
    else:
        path = job / ("conditioned-" + view + ".png")
        if not path.exists() and not path.is_symlink():
            path = job / (view + ".png")
        expected = conditioning["views"][view]["sha256"]
    if path.is_symlink() or sha(path) != expected:
        raise ValueError("Texture reference failed the conditioning digest check")
    return path, expected


def pack_maps(model, stage, report):
    from PIL import Image
    from mesh_metrics import load
    doc, _ = load(model)
    parts = _parts(model, doc)
    primitive, = doc["meshes"][0]["primitives"]
    if (len(doc["meshes"]) != 1 or len(doc["materials"]) != 1 or
            len(doc["images"]) != 2 or len(doc["textures"]) != 2 or
            doc["accessors"][primitive["indices"]]["count"] != report["faces"] * 3):
        raise ValueError("Unexpected geometry or material layout")
    pbr = doc["materials"][primitive["material"]]["pbrMetallicRoughness"]
    reserved = {a["bufferView"] for a in doc["accessors"]}
    mv = report["engine"] == "MV-Adapter"
    maps = [("baseColorTexture", "albedo")]
    if mv:
        mr = doc["textures"][pbr["metallicRoughnessTexture"]["index"]]["source"]
        reserved.add(doc["images"][mr]["bufferView"])
    else:
        maps.append(("metallicRoughnessTexture", "metallic_roughness"))
    for slot, name in maps:
        image = doc["images"][doc["textures"][pbr[slot]["index"]]["source"]]
        view = image["bufferView"]
        path = stage / (name + ".png")
        if (view in reserved or path.is_symlink() or sha(path) != report[name + "_sha256"]):
            raise ValueError("Invalid texture buffer or image digest")
        reserved.add(view)
        with Image.open(path, formats=["PNG"]) as png:
            if png.mode != "RGB" or png.size != (report["atlas"],) * 2:
                raise ValueError("Unexpected texture map dimensions or channels")
            png.load()
        parts[view] = path.read_bytes()
        image["mimeType"] = "image/png"
    if mv:
        pbr["baseColorFactor"] = [1, 1, 1, 1]
        extras = {"texture":"MV-Adapter", "references":["front"], "cameras":6, "per_view":1024,
                  "atlas":report["atlas"], "metallic_roughness":"native",
                  "blend":report["blend"], "projection":report["projection"],
                  "seam_correction":report["seam_correction"], "seam_method":report["seam_method"]}
    else:
        pbr.update(baseColorFactor=[1, 1, 1, 1], metallicFactor=1, roughnessFactor=1)
        extras = {"texture":"UltraTex", "references":report["views"], "cameras":report["cameras"],
                  "tilt":report["tilt"], "mr_cameras":report["mr_cameras"]}
    doc["asset"].setdefault("extras", {})["comfy_bridge"] = extras
    painted = stage / "painted.glb"
    painted.write_bytes(_pack(doc, parts))
    validate_mesh(painted)
    return painted


def apply_texture(model: Path, info, mode, policy, uid, check, options=None):
    if mode not in ("auto", "mv-adapter", "native", "ultratex"):
        raise ValueError("Unknown texture mode")
    options = {**TEXTURE_DEFAULTS, **(options or {})}
    record = info["texture"] = dict(requested=mode, applied=None, seconds=0, options=options)
    job = model.parent
    start = time.monotonic()
    interrupted = False

    def poll():
        nonlocal interrupted
        try:
            check()
        except BaseException:
            interrupted = True
            raise

    poll()
    try:
        record["selected"] = installation_default() if mode == "auto" else mode
        if record["selected"] == "native":
            record["applied"] = "native"
            return
        mv = record["selected"] == "mv-adapter"
        runtime = policy.get("runtimes", {}).get(record["selected"], {})
        permitted(runtime.get("gpu", policy["gpu"]), uid)
        atlas = info["surface_processing"]["uv_size"]
        conditioning = info["conditioning"]
        front, reference_hash = reference(job, conditioning)
        hashes = {"front": reference_hash}
        views, tilt = options["texture_views"], options["texture_tilt"]
        flags = ["--views", views, "--tilt", tilt]
        if not mv and options["texture_refs"] == "all":
            for name in ("left", "back", "right"):
                if name in conditioning["views"]:
                    path, hashes[name] = reference(job, conditioning, name)
                    flags.extend(["--" + name, path])
        record.update(atlas=atlas, reference_sha256=reference_hash, reference_hashes=hashes,
                      sha256_input=sha(model))
        env = dict(os.environ, PRJ=str(ROOT), OMP_NUM_THREADS=str(min(policy["threads"],
                   runtime.get("threads", policy["threads"]))))
        with TemporaryDirectory(dir=job, prefix="paint-", ignore_cleanup_errors=True) as tmp:
            stage = Path(tmp)
            if mv:
                blend = options["texture_blend"]
                if blend not in ("front", "legacy"):
                    raise ValueError("texture_blend must be front or legacy")
                env["COMFY3D_MV_BLEND"] = blend
                enabled = options["texture_seam_correction"]
                if type(enabled) is not bool:
                    raise ValueError("texture_seam_correction must be a boolean")
                env["COMFY3D_MV_SEAM_CORRECTION"] = "1" if enabled else "0"
                run([ROOT / ".venv/bin/python", "-I", "-B", "-u", ROOT / "mv_worker.py",
                     model, front, stage, atlas], job, poll, env=env, limit=900)
                report = read(stage / "result.json")
                expected = dict(engine="MV-Adapter", atlas=atlas, sha256_input=record["sha256_input"],
                                reference_sha256=reference_hash, reference_hashes=hashes, views=["front"],
                                cameras=6, per_view=1024, seed=1, steps=50, cfg=3.0,
                                reference_conditioning_scale=1.0, metallic_roughness="native",
                                blend=blend, projection="cpu-front-v1" if blend == "front" else "cpu-depth-angle",
                                seam_method="surface-gradient-v1" if enabled else None)
                if (report.get("seam_correction") is not enabled
                        or type(report.get("seam_s")) not in (int, float)
                        or not 0 <= report["seam_s"] < 900 or (not enabled and report["seam_s"] != 0)
                        or any(k not in report or report[k] != v for k, v in expected.items())):
                    raise ValueError("MV-Adapter receipt does not match mesh, reference, atlas or settings")
            else:
                run([ROOT / ".venv/bin/python", "-u", ROOT / "ultratex_worker.py", *flags, model, front, stage, atlas],
                    job, poll, env=env, limit=900)
                report = read(stage / "result.json")
                if (report["engine"] != "UltraTex" or report["atlas"] != atlas or
                        report["sha256_input"] != record["sha256_input"] or
                        report["reference_sha256"] != reference_hash or report["reference_hashes"] != hashes or
                        report["views"] != list(hashes) or report["cameras"] != views or report["mr_cameras"] != 6 or
                        (views == 10 and not report.get("diagonal")) or type(report["tilt"]) is not int or
                        (tilt != -1 and report["tilt"] != tilt) or (tilt == -1 and (
                            report["tilt"] not in (0, 15, 30, 45) or
                            report.get("tilt_search", {}).get("selected") != report["tilt"]))):
                    raise ValueError("UltraTex receipt does not match mesh, references, atlas or cameras")
            painted = pack_maps(model, stage, report)
            poll()
            painted.replace(model)
            record.update(applied=record["selected"], inference=report)
            if report.get("warnings"):
                info.setdefault("warnings", []).extend(report["warnings"])
    except Exception as exc:
        if interrupted or type(exc).__name__ == "InterruptProcessingException":
            raise
        poll()
        reason = str(exc)[:320] if isinstance(exc, (ValueError, RuntimeError, TimeoutError)) else type(exc).__name__
        label = "UltraTex" if mode == "ultratex" else "MV-Adapter"
        if mode != "auto":
            record["error"] = reason
            raise RuntimeError(f"Required {label} pass failed. " + reason) from exc
        record.update(applied="native", fallback_reason=reason)
        info.setdefault("warnings", []).append(f"{label} failed. Kept native material. " + reason)
    finally:
        record["seconds"] = round(time.monotonic() - start, 3)
