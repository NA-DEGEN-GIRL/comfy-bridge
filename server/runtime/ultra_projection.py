"""Camera selection and optional albedo refinement for the native ComfyUI UltraTex nodes."""
import time

import torch
from comfy_extras.nodes_camera import CreateCameraOrbit
from comfy_extras.nodes_mesh_postprocess import BakeTextureFromViews, RenderMesh
from comfy_extras.nodes_ultratex import UltraTexConditioning, VIEW_NAMES


def orbit(core, mesh, tilt=0):
    poles = ({"poles": "tilted top and bottom", "tilt": float(tilt)}
             if tilt else {"poles": "top and bottom"})
    return core(CreateCameraOrbit, mesh, 4, 360., 0., poles)[0]


def sides(core, mesh, yaw, pitch=0.):
    return core(CreateCameraOrbit, mesh, 4, 360., 0., {"poles": "none"},
                start_yaw=yaw, start_pitch=pitch)[0]


def project(core, mesh, rig, texture, size, bg="#000000"):
    return core(RenderMesh, mesh, "texture", size, size, bg, camera_info=rig, texture=texture)


def audit_rig(core, mesh):
    return sides(core, mesh, 22.5, 35.) + sides(core, mesh, -22.5, -35.)


def coverage(core, mesh, audit, conf, baseline=None):
    """Visible pixels per camera and local regressions, excluding UV whitespace."""
    rgb, alpha = project(core, mesh, audit, conf[..., None].repeat(1, 1, 1, 3), 384)
    visible = alpha > .98
    total = visible.sum((1, 2))
    if (total < 32).any() or not torch.isfinite(rgb).all() or not (conf > 0).any():
        raise ValueError("Cannot estimate UltraTex camera coverage")
    def fraction(mask):
        return round(float((mask.sum((1, 2)) / total).mean()), 6)
    def tiles(mask):
        return mask.reshape(len(audit), 12, 32, 12, 32).sum((2, 4))
    weak = (rgb[..., 0] < .15) & visible
    zero = (rgb[..., 0] < .001) & visible
    counts = tiles(visible)
    valid = counts >= 256
    if not valid.any():
        valid = counts > 0
    def rates(mask):
        return tiles(mask)[valid] / counts[valid]
    local = rates(weak)
    added = torch.clamp(local - baseline, min=0) if baseline is not None else torch.zeros_like(local)
    stats = dict(near_zero=fraction(zero), weak=fraction(weak),
                 weak_tile_p95=round(float(torch.quantile(local, .95)), 6),
                 regression_p95=round(float(torch.quantile(added, .95)), 6),
                 regression_max=round(float(added.max()), 6))
    return stats, local


def diagnose(core, mesh, conf):
    try:
        return coverage(core, mesh, audit_rig(core, mesh), conf)[0]
    except ValueError as exc:
        return {"unavailable": str(exc)}


def probe_views(size):
    # ComfyUI's _background_rim_keep drops background-coloured surface pixels
    # near depth edges. A solid placeholder falsely drops ALL of those pixels.
    # A repeating RGB grid keeps the outside ring nonuniform, disabling this
    # colour-dependent heuristic for a geometry-only estimate.
    y, x = torch.arange(size)[:, None], torch.arange(size)[None, :]
    pattern = torch.stack(torch.broadcast_tensors(x % 2, y % 2, (x + y) % 2), -1).float()
    return pattern.unsqueeze(0).expand(6, -1, -1, -1)


def confirm_tilt(core, mesh, audit, angle, atlas):
    """Check the short-listed angle at the actual bake and camera resolutions."""
    start = time.monotonic()
    probe = probe_views(1024)
    baseline = None
    result = {"atlas": atlas, "view_size": 1024}
    for key, tilt in (("baseline", 0), ("candidate", angle)):
        color, conf = core(BakeTextureFromViews, mesh, probe, atlas, 4., True,
                       camera_info=orbit(core, mesh, tilt))
        stats, local = coverage(core, mesh, audit, conf, baseline)
        if baseline is None:
            baseline = local
        stats["loss"] = round(.75 * stats["near_zero"] + .25 * stats["weak"], 6)
        result[key] = stats
        del color, conf
    base, candidate = result["baseline"], result["candidate"]
    result["accepted"] = (base["loss"] - candidate["loss"] > .001
                          and candidate["weak"] <= base["weak"]
                          and candidate["near_zero"] <= base["near_zero"]
                          and candidate["regression_p95"] <= .08 and candidate["regression_max"] <= .40)
    result["seconds"] = round(time.monotonic() - start, 3)
    return result


def choose_tilt(core, mesh, report):
    # A separate, fixed oblique inspection rig avoids rewarding UV gutters,
    # unobservable inner shells or the views being scored for looking straight on.
    start = time.monotonic()
    # Fit the shared base cameras. The diagonal colour pass cannot repair
    # roughness/metallic, so it must not mask an unfavourable choice of poles.
    audit = audit_rig(core, mesh)
    probe = probe_views(768)
    scores = []
    baseline = None
    for angle in (0, 15, 30, 45):
        rig = orbit(core, mesh, angle)
        _, conf = core(BakeTextureFromViews, mesh, probe, 512, 4., True, camera_info=rig)
        stats, local = coverage(core, mesh, audit, conf, baseline)
        if baseline is None:
            baseline = local
        loss = .75 * stats["near_zero"] + .25 * stats["weak"]
        eligible = stats["regression_p95"] <= .08 and stats["regression_max"] <= .40
        scores.append(dict(tilt=angle, **stats, eligible=eligible, loss=round(loss, 6)))
    best = min((s for s in scores if s["eligible"]), key=lambda candidate: candidate["loss"])
    # Do not perturb the trained pole positions for a sub-0.1 percentage point gain.
    preliminary = best["tilt"] if scores[0]["loss"] - best["loss"] > .001 else 0
    confirmation = confirm_tilt(core, mesh, audit, preliminary, report["atlas"]) if preliminary else None
    selected = preliminary if confirmation and confirmation["accepted"] else 0
    reason = "no_safe_gain" if not preliminary else ("confirmed_gain" if selected else "final_resolution_veto")
    report["tilt_search"] = dict(method="oblique-coverage-v3", candidates=scores, selected=selected,
                                 preliminary=preliminary, confirmation=confirmation,
                                 audit_views=len(audit), base_views=6, min_gain=.001,
                                 regression_limits={"p95": .08, "max": .40},
                                 reason=reason,
                                 seconds=round(time.monotonic() - start, 3))
    return selected


def align(image, target):
    """Center and fit the input foreground to the node's rendered view mask without stretching."""
    def bounds(mask):
        pixels = torch.nonzero(mask >= .5)
        if len(pixels) < 4:
            raise ValueError("Texture reference or rendered view has no visible foreground")
        lo, hi = pixels.amin(0).float(), pixels.amax(0).float()
        return .5 * (lo + hi), hi - lo + 1
    src = torch.from_numpy(image[0]).to(target)
    h, w = src.shape[:2]
    origin, span = bounds(src[..., 3])
    center, extent = bounds(target)
    scale = (extent / span).min()
    y, x = [torch.arange(n, device=target.device, dtype=target.dtype) for n in target.shape]
    y = ((y - center[0]) / scale + origin[0] + .5) * (2 / h) - 1
    x = ((x - center[1]) / scale + origin[1] + .5) * (2 / w) - 1
    yy, xx = torch.meshgrid(y, x, indexing="ij")
    grid = torch.stack([xx, yy], -1)[None]
    # Sample premultiplied colour to avoid dark seams around transparent borders.
    src = torch.cat([src[..., :3] * src[..., 3:], src[..., 3:]], -1)
    pixels = torch.nn.functional.grid_sample(src.permute(2, 0, 1)[None], grid,
                                             align_corners=False).permute(0, 2, 3, 1)
    alpha = pixels[..., 3:]
    ref, model = alpha[0, ..., 0] >= .5, target >= .5
    iou = float((ref & model).sum() / (ref | model).sum())
    return (pixels[..., :3] + (1 - alpha)).clamp(0, 1), round(iou, 4)


def prepare_refs(cameras, masks, extras, report):
    # The bridge names the subject's side. Comfy names slots in orbit order.
    # Verify camera centres, including the sign, instead of trusting those labels.
    slots = {}
    for i, cam in enumerate(cameras[:4]):
        x, z = (cam["position"][k] - cam["target"][k] for k in ("x", "z"))
        name = ("left" if x > 0 else "right") if abs(x) > abs(z) else ("front" if z > 0 else "back")
        slots[name] = i
    if len(slots) != 4 or slots["front"] != 0:
        raise ValueError("Unexpected UltraTex cardinal camera axes")
    mapped = {}
    report["reference_slots"] = {"front": {"slot": 0, "key": VIEW_NAMES[0]}}
    for name, img in extras.items():
        slot = slots[name]
        key = VIEW_NAMES[slot]
        mapped[key], iou = align(img, masks[slot])
        report["reference_slots"][name] = dict(slot=slot, key=key, silhouette_iou=iou)
        if iou < .6:
            report.setdefault("warnings", []).append(f"Check {name} reference framing and direction (IoU {iou})")
    return mapped


def refine_albedo(core, mesh, cameras, images, texture, confidence, atlas, vae, empty, branch, report):
    """Bridge 6+4 adaptation. No 10-image tensor enters the 4/6-view conditioning node."""
    import nodes
    start = time.monotonic()
    size = images.shape[1]
    rig = sides(core, mesh, -45.)
    normals, masks = core(RenderMesh, mesh, "world normal", size, size, "#ffffff", camera_info=rig)
    projected, _ = project(core, mesh, rig, texture, size, "#ffffff")
    trust, _ = project(core, mesh, rig, confidence[..., None].repeat(1, 1, 1, 3), size)
    keep = ((trust[..., 0] - .70) / .10).clamp(0, 1) * masks
    cond = core(UltraTexConditioning, empty, vae, normals, masks, projected[:1], {},
                reference_mask=masks[:1])[0]
    init = torch.cat([vae.encode(view[None]) for view in projected])
    latent = {"samples": init, "noise_mask": 1. - keep}
    seed, steps, denoise = 1, 6, .60
    pred = nodes.KSampler().sample(branch, seed, steps, 1., "euler", "simple", cond, cond,
                                   latent, denoise=denoise)[0]["samples"]
    if len(pred) != 4 or not torch.isfinite(pred).all():
        raise RuntimeError("Invalid UltraTex diagonal latents")
    extra = torch.cat([nodes.VAEDecode().decode(vae, {"samples": view[None]})[0] for view in pred])
    if not torch.isfinite(extra).all():
        raise RuntimeError("Non-finite UltraTex diagonal albedo")
    extra = torch.lerp(extra, projected, keep[..., None])
    combined, confidence10 = core(BakeTextureFromViews, mesh, torch.cat((images, extra)), atlas,
                                  4., True, camera_info=cameras + rig)
    if not torch.isfinite(confidence10).all() or not (confidence10 > 0).any():
        raise RuntimeError("Invalid diagonal projection coverage")
    # Preserve reliable paint. Only allow the new cameras to influence areas
    # where their angle or visibility actually improves on the first bake.
    weight = ((confidence10 - confidence) / .1).clamp(0, 1) * ((.8 - confidence) / .1).clamp(0, 1)
    refined = torch.lerp(texture, combined, weight[..., None])
    if not torch.equal(refined[weight == 0], texture[weight == 0]):
        raise RuntimeError("Diagonal pass changed a protected texel")
    report["projection"]["albedo"] = diagnose(core, mesh, confidence10)
    report["diagonal"] = dict(method="reproject-4-v1", yaw=-45, seed=seed, steps=steps, denoise=denoise,
                              protected_pixels_unchanged=True, cameras=rig,
                              keep_range=[.70, .80], atlas_changed_fraction=round(float((weight > 0).float().mean()), 5),
                              seconds=round(time.monotonic() - start, 3))
    return refined
