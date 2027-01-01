"""Offline ComfyUI custom output nodes, with resumable download receipts."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import comfy.model_management as mm
from aiohttp import web
from backend import WORK, FACE_PRESETS, TEXTURE_DEFAULTS, MULTIVIEW_ENGINE, execute, read, valid_id
from server import PromptServer

WEB_DIRECTORY = "./web"
FILE_FIELD = ("STRING", {"default": "", "placeholder": "Upload or type a filename from input/"})
SEED = ("INT", {"default": 42, "min": 0, "max": 2147483647, "control_after_generate": False})
# Keep these before request_id so saved widget values retain their original positions.
MULTIVIEW_OPTIONS = {
    "left": FILE_FIELD, "back": FILE_FIELD, "right": FILE_FIELD,
    "engine": (["trellis", "pixal3d"], {"default": MULTIVIEW_ENGINE,
               "tooltip": "TRELLIS.2 needs front and at least one other view. Pixal3D also accepts front alone."}),
    "resolution": ([0,1024,512], {"default":0,"tooltip":"0 follows quality. Pixal3D uses 1024."}),
    "fov": ("FLOAT", {"default":20.0,"min":1.0,"max":170.0,"step":0.1,
                     "tooltip":"Pixal3D only. Leave at 20 for TRELLIS.2."}),
    "seed": SEED,
}
META = {
    "multiview": (
        "TRELLIS.2 / Pixal3D · Matched views to GLB",
        {"front": FILE_FIELD},
    ),
    "transition": (
        "MotionBricks / Kimodo · Join motions",
        {"from_id": ("STRING", {"default":""}), "to_id": ("STRING", {"default":""}),
         "engine": (["motionbricks","kimodo"],),
         "end_frame": ("INT",{"default":-1,"min":-1,"max":1000000}),
         "start_frame": ("INT",{"default":0,"min":0,"max":1000000}),
         "placement": (["align","world"],),
         "seconds": ("FLOAT",{"default":0,"min":0,"max":6,"step":0.1}),
         "prompt": ("STRING",{"default":"","multiline":True}),"seed":SEED},
    ),
    "trellis": (
        "TRELLIS.2 · Image to GLB",
        {
            "file": FILE_FIELD,
            "resolution": ([0, 512, 1024, 1536], {"default": 0, "tooltip":"0 follows quality."}),
            "atlas": ([0, 512, 1024, 2048, 4096], {"default": 0, "tooltip":"0 follows quality."}),
            "seed": SEED,
        },
    ),
    "kimodo": (
        "Kimodo 1.2 · Text or poses to motion",
        {
            "prompt": ("STRING", {"multiline": True, "default": "A person walks forward at a relaxed pace."}),
            "seconds": ("FLOAT", {"default": 3.0, "min": 1.0, "max": 10.0, "step": 0.1}),
            "steps": ("INT", {"default": 30, "min": 1, "max": 100}),
            "seed": SEED,
        },
    ),
    "gemx": (
        "GEM-X · Video to motion",
        {
            "file": FILE_FIELD,
            "camera": (["static", "background"],),
            "postprocess": ("BOOLEAN", {"default": True}),
        },
    ),
    "rig": (
        "SkinTokens · Rig a GLB",
        {"file": FILE_FIELD, "seed": SEED, "beams": ("INT", {"default": 10, "min": 1, "max": 10})},
    ),
    "views": ("GeoSAM2 · 1. Prepare 12 views", {"file": FILE_FIELD}),
    "segment": (
        "Split GLB · CPU shape / GeoSAM2",
        {
            "context_id": ("STRING", {"default": "", "placeholder": "Completed views ID"}),
            "view": ("INT", {"default": 0, "min": 0, "max": 11}),
            "parts": (
                "STRING",
                {"multiline": True, "default": "[]", "placeholder": "JSON array of named points"},
            ),
        },
    ),
}


PART=("STRING",{"default":"","placeholder":"Optional name from a split segment job"})
FACES=("INT", {"default":0,"min":0,"max":300000,"step":1,
               "tooltip":"Triangle target before UV baking. 0 follows quality. Otherwise use 1000–300000."})
QUALITY=(["default",*FACE_PRESETS], {"default":"high","tooltip":"Default is high. Explicit faces, resolution or atlas override only that field."})
MAX_SIZE=("FLOAT", {"default":0.0,"min":0.0,"max":1000000.0,"step":0.01,"round":False,
                    "tooltip":"Maximum GLB size in decimal MB. 0 disables the cap. May reduce textures, then geometry."})
TEXTURE=(["auto","mv-adapter","ultratex","native"], {"default":"auto",
         "tooltip":"Auto uses MV-Adapter (6 × 1024 px) with native fallback unless the server selects native. Explicit mv-adapter or ultratex requires success. Seam correction applies to MV-Adapter. References, views and tilt are UltraTex controls."})
TEXTURE_REFS=(["front","all"], {"default":TEXTURE_DEFAULTS["texture_refs"],
              "tooltip":"UltraTex reference images. Front uses only the front. All uses every supplied view, including the front."})
TEXTURE_VIEWS=("INT", {"default":TEXTURE_DEFAULTS["texture_views"],"min":6,"max":10,"step":4,
               "tooltip":"Internal UltraTex cameras. Choose 6 or 10, independent of the number of input images."})
TEXTURE_TILT=("INT", {"default":TEXTURE_DEFAULTS["texture_tilt"],"min":-1,"max":60,"step":1,
              "tooltip":"UltraTex defaults to -1 (auto). Visibility can favor 0°. Set 0 to force vertical cameras or 1–60 to pin a tilt."})
TEXTURE_SEAM=("BOOLEAN", {"default":TEXTURE_DEFAULTS["texture_seam_correction"],
              "tooltip":"MV-Adapter only. Blend color seams between views. Disable to retain the raw projection."})
TEXTURE_BLEND=(["front","legacy"], {"default":TEXTURE_DEFAULTS["texture_blend"],
               "tooltip":"MV-Adapter only. Front favors the frontal camera and attenuates depth edges. Legacy restores the previous projection. Seam correction is independent."})
MESH_OPTIONS={"faces":FACES,"quality":QUALITY,"max_size_mb":MAX_SIZE,"texture":TEXTURE,
              "texture_refs":TEXTURE_REFS,"texture_views":TEXTURE_VIEWS,"texture_tilt":TEXTURE_TILT,"texture_seam_correction":TEXTURE_SEAM,
              "texture_blend":TEXTURE_BLEND}
POSE_FRAME = ("INT", {"default": -1, "min": -1, "max": 8999, "step": 1,
                      "tooltip": "Zero-based source frame. Leave at -1 to omit."})
EXTRA={"trellis":MESH_OPTIONS,"multiview":MESH_OPTIONS,
       "kimodo": {"reference": ("STRING", {"default": "", "placeholder": "Completed Kimodo, GEM-X or transition job ID"}),
                  "reference_frame": POSE_FRAME,
                  "at": ("FLOAT", {"default": -1.0, "min": -1.0, "max": 10.0, "step": .01, "round": False,
                                   "tooltip": "Target seconds at 30 fps. Set with reference_frame or leave both at -1."}),
                  "prepare": POSE_FRAME, "recover": POSE_FRAME},
       "rig":{"mode":(["auto","weights"],),"postprocess":("BOOLEAN",{"default":False}),"part":PART},
       "segment":{"split":("BOOLEAN",{"default":False,"tooltip":"Export individual GLBs for GeoSAM2. CPU shape always exports them."}),
                  "file":FILE_FIELD,"part":PART},"views":{"part":PART}}

META["speech"] = ("ZONOS3-Small · Local dialogue to WAV and Ogg",
                  {"text": ("STRING", {"default": "", "multiline": True})})
EXTRA["speech"] = {
    "language": (["ko", "en"], {"default": "ko"}),
    "voice": (["any", "male", "female"], {"default": "any"}),
    "direction": ("STRING", {"default": "", "multiline": True}),
    "takes": ("INT", {"default": 5, "min": 1, "max": 10}),
    "seed": SEED,
    "reference": FILE_FIELD,
    "reference_text": ("STRING", {"default": "", "multiline": True}),
}


def make_node(kind):
    class Worker:
        @classmethod
        def INPUT_TYPES(cls):
            return {
                "required": {} if kind == "segment" else META[kind][1],
                "optional": {
                    **(META[kind][1] if kind == "segment" else {}),
                    **(MULTIVIEW_OPTIONS if kind == "multiview" else {}),
                    "request_id": ("STRING", {"default": "", "placeholder": "Leave blank for a new job"}),
                    **EXTRA.get(kind,{})
                },
            }

        CATEGORY = "Comfy3D"
        RETURN_TYPES = ("STRING",)
        RETURN_NAMES = ("job_id",)
        FUNCTION = "produce"
        OUTPUT_NODE = True

        @classmethod
        def IS_CHANGED(cls, **kwargs):
            return float("nan")

        def produce(self, request_id="", **kwargs):
            if kind in ("trellis","multiview"):
                for key in ("faces","resolution","atlas","max_size_mb"):
                    if type(kwargs.get(key)) in (float,int) and kwargs[key]==0:
                        kwargs.pop(key)
                if kwargs.get("quality")=="default":
                    kwargs.pop("quality")
            if kind != "segment" or not kwargs.get("file"):
                mm.unload_all_models()
                mm.soft_empty_cache()
            info = execute(kind, request_id, kwargs, mm.throw_exception_if_processing_interrupted)
            images = [f for f in info["files"] if f["filename"].endswith(".png")]
            ui = {"c3d": [info["id"]], "files": info["files"]}
            if images:
                ui["images"] = images
            return {"ui": ui, "result": (info["id"],)}

    Worker.__name__ = "Comfy3D_" + kind
    return Worker


NODE_CLASS_MAPPINGS = {"Comfy3D_" + k: make_node(k) for k in META}
NODE_DISPLAY_NAME_MAPPINGS = {"Comfy3D_" + k: v[0] for k, v in META.items()}


@PromptServer.instance.routes.get("/comfy3d/jobs/{task}")
async def lookup(request):
    try:
        task = valid_id(request.match_info["task"])
        data = read(WORK / task / "status.json")
    except (ValueError, FileNotFoundError):
        raise web.HTTPNotFound()
    return web.json_response(data, headers={"Cache-Control": "no-store"})
