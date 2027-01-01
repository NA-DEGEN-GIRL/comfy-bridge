"""Offline SDXL IG2MV on the device leased by the bridge. No edits to the input GLB."""

import hashlib
import json
import os
from pathlib import Path
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parent
VENDOR = ROOT / "vendor/mv-adapter"
MODELS = VENDOR / "models"
sys.path[:0] = [str(VENDOR / "deps"), str(VENDOR), str(ROOT)]
os.environ.update(
    HF_HUB_OFFLINE="1",
    TRANSFORMERS_OFFLINE="1",
    HF_HUB_DISABLE_TELEMETRY="1",
    TORCH_FORCE_WEIGHTS_ONLY_LOAD="1",
    TOKENIZERS_PARALLELISM="false",
)
import torch
import numpy as np
from PIL import Image
from diffusers import AutoencoderKL
from mvadapter.models.attention_processor import DecoupledMVRowColSelfAttnProcessor2_0
from mvadapter.pipelines.pipeline_mvadapter_i2mv_sdxl import MVAdapterI2MVSDXLPipeline
from mvadapter.schedulers.scheduling_shift_snr import ShiftSNRScheduler
from mv_geo import Mesh, preprocess_image


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def init():
    if not os.environ.get("CUDA_VISIBLE_DEVICES") or torch.cuda.device_count() != 1:
        raise RuntimeError("MV-Adapter needs exactly one leased CUDA device")
    options = dict(
        local_files_only=True, use_safetensors=True, torch_dtype=torch.float16
    )
    vae = AutoencoderKL.from_pretrained(str(MODELS / "vae"), **options)
    pipe = MVAdapterI2MVSDXLPipeline.from_pretrained(
        str(MODELS / "base"), vae=vae, **options
    )
    pipe.scheduler = ShiftSNRScheduler.from_scheduler(
        pipe.scheduler, shift_mode="interpolated", shift_scale=8.0, scheduler_class=None
    )
    pipe.init_custom_adapter(
        num_views=6, self_attn_processor=DecoupledMVRowColSelfAttnProcessor2_0
    )
    pipe.load_custom_adapter(
        str(MODELS / "adapter"),
        weight_name="mvadapter_ig2mv_sdxl.safetensors",
        local_files_only=True,
    )
    pipe.to(device="cuda", dtype=torch.float16)
    pipe.cond_encoder.to(device="cuda", dtype=torch.float16)
    pipe.enable_vae_slicing()
    return pipe


def main(model, front, out, atlas):
    if atlas not in (512, 1024, 2048, 4096):
        raise ValueError("Unsupported MV-Adapter atlas")
    start = perf_counter()
    side, seed = 1024, 1
    mesh = Mesh(model)
    with Image.open(front, formats=["PNG"]) as image:
        ref = preprocess_image(image.convert("RGBA"), side, side)
    controls = mesh.controls(side)
    pipe = init()
    torch.manual_seed(seed)
    control = torch.from_numpy(controls).permute(0, 3, 1, 2).to("cuda")
    torch.cuda.synchronize()
    ready = perf_counter()
    photos = pipe(
        "high quality",
        height=side,
        width=side,
        num_inference_steps=50,
        guidance_scale=3.0,
        num_images_per_prompt=6,
        control_image=control,
        control_conditioning_scale=1.0,
        reference_image=ref,
        reference_conditioning_scale=1.0,
        negative_prompt="watermark, ugly, deformed, noisy, blurry, low contrast",
        cross_attention_kwargs={"scale": 1.0},
        generator=torch.Generator(device="cuda").manual_seed(seed),
    ).images
    torch.cuda.synchronize()
    predicted = perf_counter()
    if len(photos) != 6 or not all(
        p.size == (side, side) and np.asarray(p).std() > 1 for p in photos
    ):
        raise ValueError("Invalid MV-Adapter views")
    flag = os.environ.get("COMFY3D_MV_SEAM_CORRECTION", "1")
    if flag not in ("0", "1"):
        raise ValueError("Invalid MV-Adapter seam setting")
    blend = os.environ.get("COMFY3D_MV_BLEND", "front")
    record = mesh.bake(photos, out, atlas, seam_correction=flag == "1", blend=blend)
    record.update(
        engine="MV-Adapter",
        model="mvadapter_ig2mv_sdxl",
        source_commit="4277e0018232bac82bb2c103caf0893cedb711be",
        weights_manifest_sha256=sha(VENDOR / "hashes.json"),
        views=["front"],
        cameras=6,
        per_view=side,
        seed=seed,
        steps=50,
        cfg=3.0,
        reference_conditioning_scale=1.0,
        metallic_roughness="native",
        sha256_input=sha(model),
        reference_sha256=sha(front),
        reference_hashes={"front": sha(front)},
        albedo_sha256=sha(out / "albedo.png"),
        peak_mib=round(torch.cuda.max_memory_allocated() / 1024**2),
        prep_s=round(ready - start, 3),
        generation_s=round(predicted - ready, 3),
        bake_s=round(perf_counter() - predicted, 3),
    )
    if record["uv_visibility_warning"]:
        record["warnings"] = [
            "MV-Adapter saw less than 35% of surface texels. Inspect occluded surfaces."
        ]
    (out / "result.json").write_text(json.dumps(record, indent=2, allow_nan=False))


if __name__ == "__main__":
    main(*map(Path, sys.argv[1:4]), int(sys.argv[4]))
