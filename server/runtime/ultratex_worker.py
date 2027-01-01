"""Isolated, offline UltraTex inference on a bridge-generated static GLB.

Only the two baked PNGs and a receipt leave this process. The caller owns the
GLB and can keep the native material if any stage fails.
"""
import argparse
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import struct
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace


VIEW_SIZE = 1024
PASSES = (("albedo", 1, 4), ("metallic_roughness", 4, 8))
WEIGHTS = {
    "model": "flux-2-klein-base-9b_int8_convrot.safetensors",
    "vae": "ultratex_flux2_vae_fp32.safetensors",
    "conditioning": "flux-2-klein-9b_empty_prompt.safetensors",
    "distill": "flux-2-klein-9b_distill_lora_avg_rank_345_bf16.safetensors",
    "albedo": "ultratex_flux2_klein_9b_albedo_lora_bf16.safetensors",
    "metallic_roughness": "ultratex_flux2_klein_9b_metallic_roughness_lora_bf16.safetensors",
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def source_layout(raw):
    # Get3DComponents merges all primitives and instances. Refuse that before
    # baking since a merged result cannot be put back onto a single material.
    if len(raw) < 28:
        raise ValueError("Truncated input GLB")
    magic, version, length, size, tag = struct.unpack_from("<4sIII4s", raw)
    if (magic, version, length, tag) != (b"glTF", 2, len(raw), b"JSON") or size > len(raw) - 28:
        raise ValueError("Expected a binary glTF 2.0 mesh")
    doc = json.loads(raw[20:20 + size])
    if any("uri" in obj for key in ("buffers", "images") for obj in doc.get(key, [])):
        raise ValueError("UltraTex requires self-contained GLB resources")
    if (len(doc.get("meshes", [])) != 1 or len(doc["meshes"][0]["primitives"]) != 1
            or [n["mesh"] for n in doc.get("nodes", []) if "mesh" in n] != [0]
            or doc.get("skins") or doc.get("animations")):
        raise ValueError("UltraTex requires a single static mesh with one primitive and one instance")
    p = doc["meshes"][0]["primitives"][0]
    if p.get("mode", 4) != 4 or p.get("targets") or "indices" not in p:
        raise ValueError("UltraTex expects a static indexed triangle primitive")
    attrs = p["attributes"]
    if "TEXCOORD_0" not in attrs:
        raise ValueError("UltraTex requires a UV-unwrapped mesh with TEXCOORD_0")
    accessors = doc["accessors"]
    vertices = accessors[attrs["POSITION"]]["count"]
    uv = accessors[attrs["TEXCOORD_0"]]
    indices = accessors[p["indices"]]["count"]
    if uv["type"] != "VEC2" or uv["count"] != vertices or vertices < 3 or not indices or indices % 3:
        raise ValueError("Invalid triangle or per-vertex UV layout")
    for material in doc.get("materials", []):
        pbr = material.get("pbrMetallicRoughness", {})
        for key in ("baseColorTexture", "metallicRoughnessTexture"):
            tex = pbr.get(key, {})
            if tex.get("texCoord", 0) or "KHR_texture_transform" in tex.get("extensions", {}):
                raise ValueError("UltraTex requires untransformed TEXCOORD_0 for both material maps")
    return vertices, indices // 3


def validate_mesh(mesh, layout):
    import numpy as np
    from comfy_extras.nodes_mesh_postprocess import _normalize_uvs_to_unit

    vertices, faces = layout
    if tuple(mesh.vertices.shape) != (1, vertices, 3) or tuple(mesh.faces.shape) != (1, faces, 3):
        raise ValueError("ComfyUI import changed the source geometry layout")
    if mesh.uvs is None or tuple(mesh.uvs.shape) != (1, vertices, 2):
        raise ValueError("ComfyUI could not read the source UV layout")
    uv = mesh.uvs[0].cpu().numpy()
    # BakeTextureFromViews silently refits tiled UVs. The original GLB must
    # sample the baked pixels as-is, with no UV transformation or V flip.
    if not np.isfinite(uv).all() or not np.array_equal(uv, _normalize_uvs_to_unit(uv)):
        raise ValueError("Non-finite or tiled UVs cannot be baked without changing TEXCOORD_0")
    a, b, c = uv[mesh.faces[0].cpu().numpy()].transpose(1, 0, 2)
    ab, ac = b - a, c - a
    if not np.any(ab[:, 0] * ac[:, 1] != ab[:, 1] * ac[:, 0]):
        raise ValueError("All source UV triangles have zero area")


def core(cls, *args, **kwargs):
    if getattr(cls, "hidden", None) is None:
        cls.hidden = SimpleNamespace(unique_id=None, prompt=None, extra_pnginfo=None)
    return cls.execute(*args, **kwargs).result


def reference_image(raw):
    import numpy as np
    from PIL import Image

    with Image.open(BytesIO(raw), formats=["PNG"]) as im:
        if im.mode != "RGBA":
            raise ValueError("UltraTex expects the conditioned front PNG with its RGBA foreground mask")
        im.thumbnail((VIEW_SIZE, VIEW_SIZE), Image.Resampling.LANCZOS)
        if im.getchannel("A").getextrema()[1] < 128:
            raise ValueError("UltraTex front image has no visible foreground")
        return np.array(im, dtype=np.float32)[None] / 255.0


def save_map(path, label, texture, atlas):
    import numpy as np
    from PIL import Image
    import torch

    if (tuple(texture.shape) != (1, atlas, atlas, 3) or not torch.isfinite(texture).all()
            or texture.std().item() <= .01):
        raise RuntimeError(f"UltraTex returned an invalid or empty {label} bake")
    # Match ApplyTextureToMesh and nodes_save_3d.mesh_item_to_glb_bytes:
    # no gamma conversion, truncate to uint8, and pack glTF ORM without AO.
    rgb = (texture[0].float().clamp(0, 1).cpu().numpy() * 255).astype(np.uint8)
    if label == "metallic_roughness":
        rgb[..., 0] = 255
    Image.fromarray(rgb).save(path, format="PNG", compress_level=4)
    return sha(path.read_bytes())


def infer(source, layout, rgba, stage, atlas, report, extras=None, tilt=-1):
    root = Path(os.environ.get("PRJ", Path(__file__).resolve().parent))
    weights = Path(os.environ.get("WEIGHTS", Path(__file__).resolve().parent / "weights")) / "texture_lab"
    sys.path.insert(0, str(root / "ComfyUI"))
    sys.argv = [sys.argv[0], "--offline", "--disable-smart-memory", "--disable-metadata",
                "--models-directory", str(weights), "--temp-directory", str(stage / "temp"),
                "--bf16-unet", "--fp32-vae"]
    import comfy.options
    comfy.options.enable_args_parsing()
    import torch
    import folder_paths
    import nodes
    from comfy_api.latest import Types
    from ultra_projection import choose_tilt, diagnose, orbit, prepare_refs, refine_albedo
    from comfy_extras.nodes_cond import ConditioningLoader
    from comfy_extras.nodes_flux import EmptyFlux2LatentImage
    from comfy_extras.nodes_mesh_io import Get3DComponents
    from comfy_extras.nodes_mesh_postprocess import RenderMesh, BakeTextureFromViews
    from comfy_extras.nodes_ultratex import UltraTexConditioning

    if not torch.cuda.is_available() or torch.cuda.device_count() != 1:
        raise RuntimeError("UltraTex expects exactly one leased CUDA device")
    for folder in ("embeddings", "diffusion_models", "loras", "vae"):
        folder_paths.add_model_folder_path(folder, str(weights / folder), is_default=True)
    torch.cuda.reset_peak_memory_stats()
    report["device"] = torch.cuda.get_device_name(0)

    def lora(model, key, strength=1.0):
        return nodes.LoraLoaderModelOnly().load_lora_model_only(model, WEIGHTS[key], strength)[0]

    with torch.inference_mode():
        mesh = core(Get3DComponents, Types.File3D(BytesIO(source), "glb"))[0]
        validate_mesh(mesh, layout)
        for attr in ("texture", "metallic_roughness", "normal_map", "emissive", "vertex_colors", "material"):
            setattr(mesh, attr, None)
        mesh.unlit = mesh.occlusion_in_mr = False
        report["tilt"] = choose_tilt(core, mesh, report) if tilt == -1 else tilt
        report["mr_cameras"] = 6
        cameras = orbit(core, mesh, report["tilt"])
        report["base_cameras"] = cameras
        report["projection"] = {"method": "8-oblique-384", "weak_below": .15, "near_zero_below": .001}
        report["replay_texture_args"] = ["--texture", "ultratex", "--texture-refs",
                                          "all" if extras else "front", "--texture-views",
                                          str(report.get("cameras", 6)), "--texture-tilt", str(report["tilt"])]
        normals, masks = core(RenderMesh, mesh, "world normal", VIEW_SIZE, VIEW_SIZE, "#ffffff",
                              camera_info=cameras)
        if len(cameras) != 6 or not torch.isfinite(normals).all() or not (masks > .5).any():
            raise RuntimeError("UltraTex could not render six valid normal views")
        vae = nodes.VAELoader().load_vae(WEIGHTS["vae"])[0]
        empty = core(ConditioningLoader, WEIGHTS["conditioning"])[0]
        references = prepare_refs(cameras, masks, extras or {}, report)
        front = torch.from_numpy(rgba)
        cond = core(UltraTexConditioning, empty, vae, normals, masks, front[..., :3], references,
                    reference_mask=front[..., 3])[0]
        latent = core(EmptyFlux2LatentImage, VIEW_SIZE, VIEW_SIZE, 6)[0]
        model = nodes.UNETLoader().load_unet(WEIGHTS["model"], "default")[0]
        for label, seed, steps in PASSES:
            print("UltraTex", label, "seed", seed, "steps", steps, flush=True)
            branch = lora(model, "distill", .5) if label == "albedo" else model
            branch = lora(branch, label)
            pred = nodes.KSampler().sample(branch, seed, steps, 1., "euler", "simple",
                                           cond, cond, latent)[0]["samples"]
            if len(pred) != 6 or not torch.isfinite(pred).all():
                raise RuntimeError(f"UltraTex produced invalid {label} latents")
            images = torch.cat([nodes.VAEDecode().decode(vae, {"samples": x[None]})[0] for x in pred])
            if not torch.isfinite(images).all():
                raise RuntimeError(f"UltraTex produced non-finite {label} views")
            texture, confidence = core(BakeTextureFromViews, mesh, images, atlas, 4., True,
                                       camera_info=cameras)
            if not (confidence > 0).any():
                raise RuntimeError(f"UltraTex views did not project onto the source UVs for {label}")
            # The baker may suppress background-coloured pixels at depth edges.
            # Record each actual bake separately, even with identical cameras.
            report["projection"][label] = diagnose(core, mesh, confidence)
            if label == "albedo":
                if report.get("cameras", 6) == 10:
                    texture = refine_albedo(core, mesh, cameras, images, texture, confidence,
                                            atlas, vae, empty, branch, report)
            report[label + "_sha256"] = save_map(stage / (label + ".png"), label, texture, atlas)
            del texture, confidence, branch, images, pred
    torch.cuda.synchronize()
    report["peak_mib"] = round(torch.cuda.max_memory_allocated() / 2**20)


def main():
    start = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--views", type=int, choices=(6, 10), default=6)
    parser.add_argument("--tilt", type=int, choices=range(-1, 61), default=-1,
                        help="Default -1 selects by visibility. Use 0 for vertical cameras or 1–60 for a fixed tilt.")
    for name in ("left", "back", "right"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("input_glb", type=Path)
    parser.add_argument("front_rgba_png", type=Path)
    parser.add_argument("outdir", type=Path)
    parser.add_argument("atlas", type=int, choices=(512, 1024, 2048, 4096))
    args = parser.parse_args()
    out = args.outdir.resolve()
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise ValueError("UltraTex output directory must be empty")
    source = args.input_glb.read_bytes()
    layout = source_layout(source)
    reference = args.front_rgba_png.read_bytes()
    rgba = reference_image(reference)
    extras, hashes = {}, {"front": sha(reference)}
    for name in ("left", "back", "right"):
        path = getattr(args, name)
        if path is not None:
            raw = path.read_bytes()
            extras[name], hashes[name] = reference_image(raw), sha(raw)
    report = dict(engine="UltraTex", atlas=args.atlas, faces=layout[1], sha256_input=sha(source),
                  reference_sha256=sha(reference), reference_hashes=hashes, weights=WEIGHTS,
                  cameras=args.views, size=VIEW_SIZE, views=list(hashes),
                  attention="dense", sampler="euler", scheduler="simple", cfg=1.,
                  seeds=[p[1] for p in PASSES], steps=[p[2] for p in PASSES], distill_strength=.5)
    with TemporaryDirectory(dir=out) as scratch:
        stage = Path(scratch)
        infer(source, layout, rgba, stage, args.atlas, report, extras, args.tilt)
        report["elapsed"] = round(time.monotonic() - start, 3)
        (stage / "result.json").write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
        for filename in ("albedo.png", "metallic_roughness.png", "result.json"):
            (stage / filename).replace(out / filename)
    print("UltraTex complete", report["elapsed"], "s", report["peak_mib"], "MiB", flush=True)


if __name__ == "__main__":
    main()
