"""Convert a locally produced NVIDIA GEM-X result into a pickle-free download."""

import json
import sys
from pathlib import Path

import numpy as np
import torch
from gem.inference.timing import prediction_fps

job = Path(sys.argv[1])
types = [bytes, np._core.multiarray._reconstruct, np.ndarray, np.dtype]
types.extend(
    type(np.dtype(t)) for t in (np.float16, np.float32, np.float64, np.int32, np.int64, np.uint8, np.bool_)
)
with torch.serialization.safe_globals(types):
    data = torch.load(job / "motion.pt", map_location="cpu", weights_only=True)
if data.get("format") not in ("gem_motion_predictions_v1", "gem_body_video_predictions_v1"):
    raise ValueError("Unknown GEM-X data format")
arr = {}


def collect(path, value):
    if isinstance(value, np.ndarray):
        value = torch.as_tensor(value)
    if torch.is_tensor(value):
        x = value.detach().cpu()
        if x.dtype in (torch.float16, torch.bfloat16):
            x = x.float()
        x = x.numpy()
        if not np.isfinite(x).all():
            raise ValueError("Invalid motion data in " + path)
        arr[path] = x
    elif isinstance(value, dict):
        for k, v in value.items():
            collect(path + "_" + k, v)


for name, key in [("world", "pred_soma_params_global"), ("camera", "pred_soma_params_incam")]:
    collect(name, data[key])
if not any(k.startswith("world_") for k in arr):
    raise ValueError("No global motion")
frames = int(torch.as_tensor(data["length"]).reshape(-1)[0].item())
fps = float(prediction_fps(data))
if frames < 2 or not 0 < fps <= 500 or not any(frames in v.shape for v in arr.values()):
    raise ValueError("Invalid frame count or timing")
meta = {
    "engine": "NVIDIA GEM-X native77",
    "postprocessed": bool(data.get("postprocessing")),
    "frames": frames,
    "fps": round(fps, 5),
    "layout": {k: list(v.shape) for k, v in arr.items()},
    "coordinates": data.get("coordinates", {}),
    "retargeted": False,
}
np.savez_compressed(job / "motion.npz", **arr, frames=frames, fps=fps)
(job / "motion-info.json").write_text(json.dumps(meta, indent=2, allow_nan=False))
if frames<=9000:
    import os
    from gem.motion.geometry import MotionGeometry
    model=MotionGeometry(soma_assets=Path(os.environ["WEIGHTS"])/"soma",device="cuda",apply_correctives=False)
    parameters={k[6:]:torch.from_numpy(v) for k,v in arr.items() if k.startswith("world_")}
    pieces=[part["joints"][0] for _,part in model.iter_chunks(parameters)]
    xyz=torch.cat(pieces,dim=0).numpy()
    if xyz.shape!=(frames,77,3) or not np.isfinite(xyz).all():raise ValueError("GEM-X preview joint layout mismatch")
    (job/"motion-preview.json").write_text(json.dumps({"fps":fps,"positions":np.round(xyz.astype(float),5).tolist()},allow_nan=False,separators=(",",":")))
