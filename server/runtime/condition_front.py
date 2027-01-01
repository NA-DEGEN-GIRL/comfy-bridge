"""CPU-only foreground preparation. Inference always consumes the saved PNGs."""
import hashlib
import json
import os
import sys
import time
from pathlib import Path

os.environ.update(CUDA_VISIBLE_DEVICES="", OMP_NUM_THREADS="8", MKL_NUM_THREADS="8",
                  OPENBLAS_NUM_THREADS="1", OMP_DYNAMIC="FALSE", MKL_DYNAMIC="FALSE")
import numpy as np
from PIL import Image
from view_padding import pad_view


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def save_texture_reference(job, view, rgb, alpha, report):
    """Keep the full RGBA matte before Pixal composites its conditioning crop on black."""
    reference = job / ("texture-" + view + ".png")
    Image.fromarray(np.dstack((rgb, alpha))).save(reference)
    hashes = report.setdefault("texture_reference_hashes", {})
    hashes[view] = digest(reference)
    if view == "front":
        report["texture_reference_sha256"] = hashes[view]


def frame_matte(image, views, view, report):
    # Never add alpha to opaque input before BiRefNet decides whether it is needed.
    if len(views) < 2 or image.width == image.height:
        return image
    return pad_view(image, "trellis", view, report.setdefault("view_padding", {}))


def prepare(job, engine, views):
    assert engine in ("pixal3d", "trellis")
    assert views and views[0] == "front" and set(views) <= {"front", "left", "back", "right"}
    root = Path(os.environ["ROOT"])
    weights = Path(os.environ["WEIGHTS"]) / "native"
    started = time.monotonic()
    report = dict(version="cpu-matte-1", device="cpu", dtype="float32", threads=8, views={})
    if engine == "trellis":
        # Existing transparent TRELLIS views need neither torch startup nor resampling.
        for view in views:
            with Image.open(job / (view + ".png")) as src:
                alpha = np.asarray(src.getchannel("A"))
                if alpha.min() >= 250:
                    continue
                target = job / ("conditioned-" + view + ".png")
                canvas = frame_matte(src, views, view, report)
                canvas.save(target)
                if canvas is not src:
                    alpha = np.asarray(canvas.getchannel("A"))
            report["views"][view] = dict(mask="alpha", foreground_fraction=round(float((alpha >= 128).mean()), 6),
                mask_sha256=hashlib.sha256(alpha.tobytes()).hexdigest(), sha256=digest(target))
        if len(report["views"]) == len(views):
            report.update(dtype="uint8", threads=1)
            finish(job, report, started)
            return
    sys.path.insert(0, str(root / "ComfyUI"))
    sys.argv = [sys.argv[0], "--offline", "--cpu", "--force-fp32", "--disable-metadata",
                "--models-directory", str(weights), "--temp-directory", str(job / "temp")]
    import comfy.options
    comfy.options.enable_args_parsing()
    import torch
    import folder_paths
    import nodes  # Initialize ComfyUI's built-in node dependencies.
    from comfy_extras.nodes_bg_removal import LoadBackgroundRemovalModel, RemoveBackground
    from comfy_extras.nodes_images import ImageCropToMask

    torch.set_num_threads(8)
    torch.set_num_interop_threads(1)
    torch.use_deterministic_algorithms(True)
    torch.manual_seed(0)
    folder_paths.add_model_folder_path("background_removal", str(weights / "background_removal"), is_default=True)
    model = None
    with torch.inference_mode():
        for view in views:
            if view in report["views"]:
                continue
            with Image.open(job / (view + ".png")) as src:
                rgba = np.asarray(src.convert("RGBA"))
            rgb = torch.from_numpy(rgba[None, :, :, :3].copy()).float().div_(255)
            if rgba[:, :, 3].min() < 250:
                mask = torch.from_numpy(rgba[None, :, :, 3].copy()).float().div_(255)
                method = "alpha"
            else:
                if model is None:
                    name = "birefnet.safetensors"
                    model = LoadBackgroundRemovalModel.execute(name).result[0]
                    if model.load_device.type != "cpu" or model.dtype != torch.float32:
                        raise RuntimeError("Expected CPU float32 foreground model")
                    report["mask_model_sha256"] = digest(Path(folder_paths.get_full_path_or_raise("background_removal", name)))
                mask = RemoveBackground.execute(model, rgb, 1024).result[0]
                method = "BiRefNet"
            if mask.device.type != "cpu" or not torch.isfinite(mask).all() or int((mask > .5).sum()) < 8:
                raise ValueError("No visible foreground. Supply an image with an alpha channel.")
            alpha = mask[0].clamp(0, 1).mul(255).round().byte().numpy()
            if engine == "pixal3d":
                save_texture_reference(job, view, rgba[:, :, :3], alpha, report)
                crop = ImageCropToMask.execute(rgb, mask, 1024, 1024, 1.1, 0, "#000000").result[0]
                result = crop[0].clamp(0, 1).mul(255).round().byte().numpy()
            else:
                result = rgba.copy()
                result[:, :, 3] = alpha
                # Both trellis.cpp binaries auto-segment unless alpha drops below 250.
                # A transparent border encodes a full-frame matte without losing pixels.
                if alpha.min() >= 250 and (len(views) == 1 or result.shape[0] == result.shape[1]):
                    result = np.pad(result, ((1, 1), (1, 1), (0, 0)))
            target = job / ("conditioned-" + view + ".png")
            output = Image.fromarray(result)
            fraction = float((mask > .5).float().mean())
            if engine == "trellis":
                canvas = frame_matte(output, views, view, report)
                if canvas is not output:
                    alpha = np.asarray(canvas.getchannel("A"))
                    fraction = float((alpha >= 128).mean())
                output = canvas
            output.save(target)
            report["views"][view] = dict(mask=method, foreground_fraction=round(fraction, 6),
                mask_sha256=hashlib.sha256(alpha.tobytes()).hexdigest(), sha256=digest(target))
    if engine == "pixal3d":
        report.update(node="Pixal3DConditioning", checkpoint="pixal3d_int8_convrot.safetensors", pad_factor=1.1)
    finish(job, report, started)


def finish(job, report, started):
    report.update(report["views"]["front"])
    report["seconds"] = round(time.monotonic() - started, 3)
    (job / "conditioning.json").write_text(json.dumps(report))


if __name__ == "__main__":
    prepare(Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3:])
