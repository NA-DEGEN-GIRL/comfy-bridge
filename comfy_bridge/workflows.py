"""The CLI parser and the machine-readable command catalog share these definitions."""

import argparse
import json
import math
import re
import textwrap
from pathlib import Path

from . import JOB_ID, BridgeError, check_id, invalid
from .voices import (
    LANGUAGES,
    SPEECH_REFERENCE,
    TRANSCRIPT_LIMIT,
    check_reference,
    check_speech_text,
    load_profile,
)

SEED = {"type": "int", "min": 0, "max": 2147483647, "default": 42}
GLB = {
    "type": "source",
    "extensions": [".glb"],
    "job_types": ["trellis", "multiview", "segment"],
}
IMAGE = {"type": "source", "extensions": [".png", ".webp", ".jpg", ".jpeg"]}
MOTION = {"type": "job_id", "job_types": ["kimodo", "gemx", "transition"]}
PART = {"type": "text", "default": "", "max_chars": 64}
TRELLIS_PRESETS = {
    "preview": {"faces": 6000, "resolution": 512, "atlas": 1024},
    "low": {"faces": 6000, "resolution": 1024, "atlas": 1024},
    "medium": {"faces": 15000, "resolution": 1024, "atlas": 1024},
    "high": {"faces": 30000, "resolution": 1024, "atlas": 1024},
    "max": {"faces": 50000, "resolution": 1024, "atlas": 2048},
    "source": {"faces": 300000, "resolution": 1024, "atlas": 4096},
}
DEFAULT_QUALITY = "high"
FACE_PRESETS = {name: values["faces"] for name, values in TRELLIS_PRESETS.items()}
MV_TEXTURE_MODES = ("auto", "mv-adapter")
MV_ADAPTER_CONSTRAINTS = {
    "reference_view": "front",
    "views": 6,
    "view_size": 1024,
    "reference_scale": 1.0,
    "seed": 1,
    "steps": 50,
    "cfg": 3,
    "projection": "cpu",
    "blend_default": "front",
    "seam_correction_default": True,
    "replaces": ["base_color"],
    "preserves": ["metallic_roughness"],
}
ULTRATEX_INPUTS = {
    "texture_refs": {
        "type": "text",
        "choices": ["front", "all"],
        "default": "front",
        "help": "Only with --texture ultratex. all reuses every supplied direction. "
        "With one input both modes use front.",
    },
    "texture_views": {
        "type": "int",
        "choices": [6, 10],
        "default": 6,
        "help": "Only with --texture ultratex. Experimental 10 adds four color views "
        "to the base six. Metallic and roughness use six. No extra uploads.",
    },
    "texture_tilt": {
        "type": "int",
        "min": 0,
        "max": 60,
        "special_values": ["auto"],
        "default": "auto",
        "help": "Only with --texture ultratex. Top and bottom camera tilt from vertical in whole degrees. "
        "auto selects by mesh visibility and can keep 0. Use 0 to force vertical cameras.",
    },
}
# Zero disables the UltraTex tilt search for other modes and legacy workers.
INACTIVE_TILT = 0
ULTRATEX_CONSTRAINTS = {
    "requires": {"texture": "ultratex"},
    "inputs": list(ULTRATEX_INPUTS),
    "native_texture_tilt": INACTIVE_TILT,
    "reference_directions": {"front": ["front"], "all": "all_supplied_directions"},
    "projection_cameras": {
        "6": {"color": 6, "metallic_roughness": 6},
        "10": {"color": 10, "metallic_roughness": 6, "experimental": True},
    },
    "tilt_unit": "degrees_from_vertical",
}
MESH_INPUTS = {
    "quality": {
        "type": "text",
        "choices": list(FACE_PRESETS),
        "default": DEFAULT_QUALITY,
        "target_faces": FACE_PRESETS,
        "help": "Quality preset with triangle targets ("
        + ", ".join(f"{k}={v}" for k, v in FACE_PRESETS.items())
        + ").",
    },
    "faces": {
        "type": "int",
        "min": 1000,
        "max": 300000,
        "default": FACE_PRESETS[DEFAULT_QUALITY],
        "help": "Override only the triangle target",
    },
    "texture": {
        "type": "text",
        "choices": ["auto", "mv-adapter", "ultratex", "native"],
        "aliases": {"mvadapter": "mv-adapter"},
        "default": "auto",
        "auto_default": "mv-adapter",
        "auto_fallback": "native",
        "help": "auto uses the worker default (normally MV-Adapter 1024) with native fallback. "
        "mv-adapter (alias mvadapter) or ultratex requires success. native keeps the engine material.",
    },
    "texture_blend": {
        "type": "text",
        "choices": ["front", "legacy"],
        "default": MV_ADAPTER_CONSTRAINTS["blend_default"],
        "requires": {"texture": list(MV_TEXTURE_MODES)},
        "help": "Only for auto or mv-adapter. front (default) prioritizes the front view. "
        "legacy restores the previous projection. Seam correction is independent.",
    },
    "texture_seam_correction": {
        "type": "bool",
        "default": MV_ADAPTER_CONSTRAINTS["seam_correction_default"],
        "requires": {"texture": list(MV_TEXTURE_MODES)},
        "help": "Only for auto or mv-adapter. Correct color seams between MV-Adapter views. "
        "Use --no-texture-seam-correction to skip this step.",
    },
    **ULTRATEX_INPUTS,
    "max_size_mb": {
        "type": "float",
        "min": 0.000001,
        "default": None,
        "bytes_per_unit": 1000000,
        "help": "Optional final GLB limit in decimal MB (1 MB = 1,000,000 bytes). "
        "The worker may reduce textures and then geometry to meet the limit.",
    },
}
FACE_RULE = (
    "Explicit flags override individual preset values. The preset name is preserved. "
    "Omitting --quality selects high. The final count may differ from the target."
)
TEXTURE_RULE = (
    "MV-Adapter uses the front reference to generate six 1024 px views. "
    "CPU projection replaces base color and preserves metallic and roughness. "
    "MV-Adapter favors the front view and corrects color seams by default. "
    "Use --texture-blend legacy for the previous projection. Use --no-texture-seam-correction "
    "to skip correction on either blend. These controls require auto or mv-adapter. "
    "The final atlas follows the mesh settings. Check info.texture.applied and warnings in the receipt. "
    "Only --texture ultratex enables --texture-refs, --texture-views and --texture-tilt. "
    "UltraTex uses only the front image by default. Use --texture-refs all to reuse every input. "
    "Tilt defaults to auto. Use --texture-tilt 0 to skip the search. "
    "Review model licenses before release."
)
TRELLIS_DEFAULTS = {str(r): FACE_PRESETS[DEFAULT_QUALITY] for r in (512, 1024, 1536)}
TASKS = {
    "trellis": {
        "model": "TRELLIS.2",
        "output": "textured GLB",
        "examples": {
            "character_or_fine_detail": "comfy-bridge trellis front.png --quality high --atlas 2048 --submit-only",
            "ultratex_auto_tilt": "comfy-bridge trellis front.png --texture ultratex --texture-tilt auto --submit-only",
        },
        "inputs": {
            "source": IMAGE,
            "resolution": {"type": "int", "choices": [512, 1024, 1536], "default": 1024,
                           "help": "Geometry grid resolution. Use --atlas for texture detail."},
            "atlas": {
                "type": "int",
                "choices": [512, 1024, 2048, 4096],
                "default": 1024,
                "help": "Baked texture size in pixels. Try 2048 for facial features or fine patterns. "
                "The triangle target stays the same, but a rerun can change the mesh. "
                "A file size limit can reduce the final atlas.",
            },
            "seed": SEED,
            **MESH_INPUTS,
        },
        "constraints": {
            "mv-adapter": MV_ADAPTER_CONSTRAINTS,
            "ultratex": ULTRATEX_CONSTRAINTS,
            "quality_defaults": TRELLIS_PRESETS,
            "default_faces_by_resolution": TRELLIS_DEFAULTS,
        },
        "rules": [
            "Use trellis for one image. For 2-4 matched images see comfy-bridge multiview --help. "
            "TRELLIS.2 is the default. Front and back alone are enough.",
            "For ordinary props use high (30000 triangles, 1024 atlas). For facial features or fine patterns "
            "try --quality high --atlas 2048 before increasing triangles if the shape looks right. "
            "Try --quality max (50000 triangles, 2048 atlas) when geometry also needs detail.",
            FACE_RULE,
            TEXTURE_RULE,
            "Preset resolution/atlas pairs are " + ", ".join(
                f"{name}={p['resolution']}/{p['atlas']}" for name, p in TRELLIS_PRESETS.items()
            ) + ".",
            "Use --resolution 1536 for an explicit high-resolution geometry experiment.",
        ],
    },
    "multiview": {
        "model": "TRELLIS.2 matched views by default, or Pixal3D with --engine pixal3d",
        "output": "GLB, model statistics and input thumbnails",
        "examples": {
            "trellis_front_back": "comfy-bridge multiview front.png --back back.png --submit-only",
            "trellis_four": "comfy-bridge multiview front.png --left left.png --back back.png --right right.png --submit-only",
            "pixal3d_single": "comfy-bridge multiview front.png --engine pixal3d --submit-only",
            "pixal3d_front_back": "comfy-bridge multiview front.png --back back.png --engine pixal3d --submit-only",
            "trellis_front_back_ultratex": "comfy-bridge multiview front.png --back back.png "
            "--texture ultratex --texture-refs all --submit-only",
            "trellis_four_ultratex": "comfy-bridge multiview front.png --left left.png --back back.png "
            "--right right.png --engine trellis --texture ultratex --texture-refs all "
            "--texture-views 10 --texture-tilt auto --submit-only",
        },
        "inputs": {
            "front": dict(IMAGE, help="Required front view at 0 degrees."),
            "left": dict(IMAGE, default="", help="Subject's left at 90 degrees. A character faces screen left."),
            "back": dict(IMAGE, default="", help="Back at 180 degrees. Front and back alone are enough."),
            "right": dict(IMAGE, default="", help="Subject's right at 270 degrees. A character faces screen right."),
            "engine": {
                "type": "text",
                "choices": ["trellis", "pixal3d"],
                "default": "trellis",
                "help": "TRELLIS.2 for 2-4 views. Select pixal3d explicitly for 1-4 views.",
            },
            "resolution": {"type": "int", "choices": [512, 1024], "default": 1024,
                           "help": "Geometry resolution also sets the atlas. 1024 gives a 2048 atlas on both engines."},
            "fov": {"type": "float", "min": 1.0, "max": 170.0, "default": 20.0,
                    "help": "Pixal3D horizontal field of view in degrees."},
            "seed": SEED,
            **MESH_INPUTS,
        },
        "constraints": {
            "camera_azimuth_degrees": {
                "front": 0,
                "left": 90,
                "back": 180,
                "right": 270,
            },
            "image_side_pixels": [32, 4096],
            "square_required_for_multiple_views": False,
            "multiple_view_padding": {
                "performed_by": "worker",
                "square_input": "unchanged",
                "rectangle": "center_on_square_of_longer_side",
                "crop": False,
                "resize": False,
                "transparent_fill": "transparent",
                "opaque_by_engine": {
                    "trellis": "remove_background_then_pad_transparent",
                    "pixal3d": "pad_black_if_background_black_else_reject",
                },
                "applies_to_ultratex_references": True,
                "receipt": "info.view_padding",
                "receipt_keys": "padded_directions_only",
                "receipt_fields": {
                    "original_size": ["width", "height"],
                    "padded_size": ["width", "height"],
                    "padding": ["left", "top", "right", "bottom"],
                    "fill": ["transparent", "black"],
                },
            },
            "distinct_view_files": True,
            "view_format": "One file per direction. Use named flags in any order. No grids or turntable sheets.",
            "side_convention": "Subject's left and right. A character in --left faces screen left.",
            "match_across_views": ["subject", "pose", "scale", "framing"],
            "ultratex_reference_view": "front",
            "mv-adapter": MV_ADAPTER_CONSTRAINTS,
            "ultratex": ULTRATEX_CONSTRAINTS,
            "by_engine": {
                "pixal3d": {
                    "resolution": [1024],
                    "quality_defaults": {
                        name: {"faces": faces, "resolution": 1024}
                        for name, faces in FACE_PRESETS.items()
                    },
                    "atlas_by_resolution": {"1024": 2048},
                    "default_faces_by_resolution": {"1024": FACE_PRESETS[DEFAULT_QUALITY]},
                    "views": [1, 2, 3, 4],
                    "single_image": "Dedicated checkpoint, alpha or BiRefNet, centered crop",
                    "multiple_images": "Alpha over black. No automatic background removal or subject alignment. "
                    "Rectangles require transparency or a black background.",
                },
                "trellis": {
                    "resolution": [512, 1024],
                    "atlas_by_resolution": {"512": 1024, "1024": 2048},
                    "quality_defaults": {
                        name: {"faces": p["faces"], "resolution": min(p["resolution"], 1024)}
                        for name, p in TRELLIS_PRESETS.items()
                    },
                    "default_faces_by_resolution": {
                        k: TRELLIS_DEFAULTS[k] for k in ("512", "1024")
                    },
                    "views": [2, 3, 4],
                    "at_least_one_of": ["left", "back", "right"],
                    "multiple_images": "Alpha cutout or CPU BiRefNet for each opaque view before transparent padding.",
                    "ignored_default_only": {"fov": 20},
                },
            },
        },
        "rules": [
            "TRELLIS.2 is the default. Supply front and any one or more of --left, --back, --right. "
            "For a single TRELLIS.2 image use comfy-bridge trellis front.png.",
            "Both engines use the same direction flags in any order. Omit missing view flags. "
            "Use one PNG, JPEG or WebP per direction, 32-4096 px per side. No grids or duplicate files. "
            "Match the subject, pose, scale and framing.",
            "For 2-4 views keep the original aspect ratio and let the worker pad each rectangle. "
            "It centers the image on a square matching its longer side without cropping or resizing. "
            "Square images need no padding. UltraTex references use the same padding.",
            "Transparent images get transparent padding. TRELLIS.2 removes opaque backgrounds first. "
            "A transparent border on an opaque image can make TRELLIS.2 skip background removal.",
            "For 2-4 Pixal3D views use transparent cutouts or a black background. "
            "The worker composites alpha over black and rejects opaque rectangles with nonblack backgrounds. "
            "Padding alone leaves the background in place.",
            "With front alone Pixal3D accepts opaque rectangles, uses alpha or removes the background, "
            "then crops the foreground automatically.",
            "Check info.view_padding for padded directions and original sizes. Older workers may require square images.",
            "All supplied views guide geometry. " + TEXTURE_RULE,
            FACE_RULE,
            "TRELLIS.2 presets use 512 for preview and 1024 for all others.",
            "FOV is for Pixal3D.",
            "Multiview has no --atlas flag. At resolution 1024 both engines use a 2048 atlas. "
            "TRELLIS.2 at 512 uses a 1024 atlas. Pixal3D requires resolution 1024.",
        ],
    },
    "transition": {
        "model": "MotionBricks or Kimodo SOMA-RP v1.2, motion in-betweening",
        "output": "joined BVH, SOMA-77 NPZ, motion JSON and seam metrics",
        "inputs": {
            "from_id": MOTION,
            "to_id": MOTION,
            "engine": {
                "type": "text",
                "choices": ["motionbricks", "kimodo"],
                "required_flag": True,
            },
            "end_frame": {"type": "int", "min": -1, "max": 1000000, "default": -1},
            "start_frame": {"type": "int", "min": 0, "max": 1000000, "default": 0},
            "placement": {
                "type": "text",
                "choices": ["align", "world"],
                "default": "align",
            },
            "seconds": {"type": "float", "min": 0.0, "max": 6.0, "default": 0.0},
            "prompt": {"type": "text", "max_chars": 1200, "default": ""},
            "seed": SEED,
        },
        "constraints": {
            "output_fps": 30,
            "min_retained_frames_per_side": 4,
            "max_total_retained_frames": 8820,
            "by_engine": {
                "motionbricks": {"omit": ["seconds", "prompt", "seed"]},
                "kimodo": {"seconds_nonzero_range": [0.4, 6], "default_seconds": 1},
            },
        },
        "rules": [
            "Keep the first clip through end-frame (-1 means last) and the second from start-frame.",
            "Cuts use zero-based source frames, inclusive. Keep at least four 30 Hz frames per side.",
            "World preserves both placements. Align moves the second clip to the first in XZ and yaw.",
            "MotionBricks selects duration. Kimodo accepts prompt, seed and 0.4 to 6 seconds (0 means 1).",
        ],
    },
    "speech": {
        "model": "ZONOS3-Small",
        "output": "WAV and OGG for each dialogue take",
        "examples": {
            "korean": 'comfy-bridge speech "[whispers] 조용히 따라와." --direction "긴장한 목소리로" --submit-only',
            "english": 'comfy-bridge speech "We made it!" --language en --voice female --takes 3 --seed 17 --submit-only',
            "reference": 'comfy-bridge speech "다시 만났네." --reference clip.wav --reference-text "오랜만이야." --submit-only',
            "profile": 'comfy-bridge speech "어서 와." --profile ./voices/aria --direction "반가운 말투로" --submit-only',
        },
        "inputs": {
            "text": {
                "type": "text", "min_chars": 1, "max_chars": 300,
                "help": "Dialogue to speak, 1 to 300 characters including any short [tags].",
            },
            "direction": {
                "type": "text", "max_chars": 500, "default": "",
                "help": "Describe the voice and delivery in up to 500 characters.",
            },
            "language": {"type": "text", "choices": LANGUAGES, "default": "ko",
                         "help": "With --profile, omit this flag to use the saved language."},
            "voice": {"type": "text", "choices": ["female", "male", "any"], "default": "any",
                      "help": "A casting hint. Use --profile to reuse a specific sample."},
            "takes": {
                "type": "int", "min": 1, "max": 10, "default": 5, "default_with_reference": 3,
                "help": "Number of takes in this job.",
            },
            "seed": SEED,
            "reference": {
                "type": "source", "extensions": [".wav"], "default": None,
                "help": "Supply the transcript with --reference-text. Voice sample format",
            },
            "reference_text": {
                "type": "text", "min_chars": 1, "max_chars": TRANSCRIPT_LIMIT, "default": None,
                "help": "Exact words in --reference, 1 to 300 characters. Remove [acting cues].",
            },
            "profile": {
                "type": "directory", "default": None, "client_only": True,
                "conflicts_with": ["reference", "reference_text"],
                "help": "Local folder saved with voice create. Reuses the WAV, transcript and language.",
            },
        },
        "constraints": {
            "speakers": 1,
            "hybrid_free_vram_gib": 28,
            "resident_cuda_free_vram_gib": 48,
            "minimum_available_host_ram_gib": 64,
            "requires_together": ["reference", "reference_text"],
            "reference_text_allows_cues": False,
            "reference": SPEECH_REFERENCE,
            "take_seed_step": 1,
            "take_seed_modulus": SEED["max"] + 1,
            "formats_per_take": ["wav", "ogg"],
            "receipt": "info.takes",
            "take_fields": ["index", "seed", "wav", "ogg", "seconds", "generation_seconds", "warnings",
                            "lead_in_seconds", "tail_seconds", "peak", "finish_reason"],
            "sample_rate_hz": 44100,
            "channels": 1,
            "warning_codes": ["long_lead_in", "long_tail", "near_silent", "short_for_text", "peak_at_full_scale",
                              "generation_limit", "check_ending"],
            "automatic_selection": False,
            "recurring_voice": {
                "new": "Choose one neutral WAV, then request strong and soft lines separately, "
                       "both using that WAV and its spoken text. Keep all three receipts.",
                "save": "voice create DIR --from-takes NEUTRAL.wav STRONG.wav SOFT.wav",
                "provenance": "Local sources.json records selected takes or an import of unknown origin.",
                "target_seconds": [8, 13],
                "gap_ms": 100,
                "reuse": "speech TEXT --profile DIR --direction DELIVERY",
                "supplied": "Use the supplied WAV and transcript or existing profile directly. Skip casting.",
            },
        },
        "rules": [
            "Use one speaker. Include spoken words and put acting instructions in --direction or short [tags]. "
            "Close each cue before the next. Omit speaker, backchannel and <|...|> control tokens.",
            "The worker selects the mode automatically. Hybrid CPU/GPU requires 28 GiB free VRAM. "
            "Resident CUDA is preferred with at least 48 GiB free. Both need 64 GiB available host RAM. "
            "The same seed can sound different across execution modes.",
            "Supply both reference flags or omit both. Use a voice you have permission to use. "
            "The clip must be a 1-15 second integer PCM WAV, mono or stereo, "
            "16/24/32-bit, 16000-48000 Hz, up to 8 MiB. Check that the voice is audible in mono.",
            (
                "For a new recurring character, choose a neutral take. Use it directly as --reference "
                "for both a strong and a soft line. Save your three selections offline with "
                "voice create DIR --from-takes NEUTRAL.wav STRONG.wav SOFT.wav. "
                "For supplied audio skip casting. Use --profile DIR instead of both reference flags. "
                "For a one-off line no profile is required."
            ),
            "Submit once for all takes. Seeds start at --seed, increment by one and wrap to 0 after 2147483647. "
            "Read info.takes in the receipt and review each WAV or OGG. No take is selected automatically. "
            "Profile assembly rejects near_silent and short_for_text takes, including older audio rechecked offline.",
        ],
    },
    "kimodo": {
        "model": "Kimodo SOMA-RP v1.2",
        "output": "motion BVH, NPZ and JSON",
        "examples": {
            "text": 'comfy-bridge kimodo "A boxer throws one punch." --submit-only',
            "clip": 'comfy-bridge kimodo "A boxer throws one punch." --reference MOTION_ID --submit-only',
            "pose": 'comfy-bridge kimodo "One right front kick." --reference MOTION_ID '
                    '--reference-frame 49 --at 1.9 --prepare 0 --recover 89 --submit-only',
        },
        "rules": [
            "Use text alone or add --reference with a completed motion ID to guide the start, middle and end.",
            "For one timed pose use --reference-frame and --at together. Source frames start at 0 at the native fps.",
            "The target rounds to the nearest output frame at 30 fps. Optional --prepare and --recover use "
            "source poses before and after it. Leave at least 9 output frames on each requested side.",
            "Inspect info.guidance, info.motion_review and the gallery. Pose matches and low feet are review aids.",
        ],
        "constraints": {"fps": 30, "source_frame_base": 0, "paired": ["reference_frame", "at"],
                        "pose_requires": ["reference"], "min_hold_margin_frames": 9},
        "inputs": {
            "prompt": {"type": "text", "max_chars": 1200},
            "seconds": {"type": "float", "min": 1, "max": 10, "default": 3.0},
            "steps": {"type": "int", "min": 1, "max": 100, "default": 30},
            "seed": SEED,
            "reference": {**MOTION, "default": None, "help": "Completed Kimodo, GEM-X or transition ID."},
            "reference_frame": {"type": "int", "min": 0, "max": 8999, "default": None,
                                "help": "Pose in the original clip, counted from zero."},
            "at": {"type": "float", "min": 0, "max": 10, "default": None,
                   "help": "Seconds in the result, before the end."},
            "prepare": {"type": "int", "min": 0, "max": 8999, "default": None,
                        "help": "Optional source frame for the preparatory stance."},
            "recover": {"type": "int", "min": 0, "max": 8999, "default": None,
                        "help": "Optional source frame for the return stance."},
        },
    },
    "gemx": {
        "model": "GEM-X",
        "output": "motion NPZ, JSON and PT",
        "examples": {"video": "comfy-bridge gemx walk.mp4 --submit-only"},
        "rules": [
            "Use GEM-X for one person in one video. The defaults are a static camera and postprocessing on.",
            "No separate pose validation job is required.",
            "Read motion.npz with motion-info.json. Inspect motion-preview.json if present.",
            "Use info.fps and info.frames from the receipt. Retarget to the character rig separately.",
        ],
        "inputs": {
            "source": {
                "type": "source",
                "extensions": [".mp4", ".mov", ".mkv", ".webm"],
            },
            "camera": {
                "type": "text",
                "choices": ["static", "background"],
                "default": "static",
                "help": "Use static for a fixed camera or background for camera motion.",
            },
            "postprocess": {"type": "bool", "default": True, "help": "Apply GEM-X postprocessing."},
        },
    },
    "rig": {
        "model": "SkinTokens",
        "output": "rigged GLB",
        "examples": {"auto": "comfy-bridge rig character.glb --submit-only"},
        "rules": [
            "By default SkinTokens creates a draft skeleton and skin weights in one job.",
            "Use --mode weights only on an existing compatible rig job or single-skin GLB.",
            "Use --part with a split segmentation ID and --mode auto.",
        ],
        "inputs": {
            "source": dict(GLB, job_types=GLB["job_types"] + ["rig"]),
            "mode": {"type": "text", "choices": ["auto", "weights"], "default": "auto"},
            "postprocess": {"type": "bool", "default": False},
            "part": PART,
            "seed": SEED,
            "beams": {"type": "int", "min": 1, "max": 10, "default": 10},
        },
    },
    "views": {
        "model": "GeoSAM2 preparation",
        "output": "12 PNG views and a context ID",
        "inputs": {"source": GLB, "part": PART},
    },
    "segment": {
        "model": "CPU shape segmentation by default, or GeoSAM2 with --parts",
        "output": "segmented GLB and separate part GLBs by default",
        "examples": {
            "cpu_shape": "comfy-bridge segment gear.glb --submit-only",
            "cpu_shape_part": "comfy-bridge segment SEGMENT_ID --part part_01 --submit-only",
            "geosam2": "comfy-bridge segment VIEWS_ID --parts points.json --view 0 --split --submit-only",
        },
        "inputs": {
            "source": dict(GLB, job_types=GLB["job_types"] + ["views"]),
            "part": dict(PART, help="CPU only. Select one input part listed in info.parts of a segment ID."),
            "parts": {"type": "json_file", "default": None,
                      "help": "Choose GeoSAM2. Supply a points JSON file and use a views ID as the source."},
            "view": {"type": "int", "min": 0, "max": 11, "default": 0,
                     "help": "GeoSAM2 view index, requires --parts."},
            "split": {"type": "bool", "default": True,
                      "help": "Export separate GLBs. Always on for CPU. With --parts it defaults to off."},
        },
        "constraints": {
            "default_engine": "cpu_shape",
            "by_engine": {
                "cpu_shape": {
                    "source": GLB,
                    "omit": ["parts", "view"],
                    "split": True,
                    "part_requires": "segment",
                    "outputs": ["generated.glb", "face-labels.npy", "segment-report.json", "part-*.glb"],
                },
                "geosam2": {
                    "source": {"type": "job_id", "job_types": ["views"]},
                    "required": ["parts"],
                    "omit": ["part"],
                    "split_default": False,
                    "view_default": 0,
                },
            },
        },
        "rules": [
            "For automatic CPU shape segmentation use a static GLB or a trellis, multiview or segment ID. "
            "No view renders or point prompts are needed.",
            "The gateway schedules a worker even for CPU splitting. Check info.engine for cpu_shape.",
            "The worker groups existing faces by geometry. A single part is valid. Names follow face count.",
            "View generated.glb alone or view the separate parts to avoid duplicate geometry.",
            "Read info.parts for the names and filenames. Use --part NAME with a split segment ID to process one part.",
            "For GeoSAM2 run views first, then pass its ID with --parts. Add --split to export separate GLBs.",
        ],
    },
}
MAX_FILE = 511 * 1024**2


def catalog():
    commands = {}
    for name, spec in TASKS.items():
        args = {}
        for key, param in spec["inputs"].items():
            flag = "default" in param or "required_flag" in param
            args[key] = {
                **param,
                "cli": "--" + key.replace("_", "-") if flag else key,
                "positional": not flag,
                "required": "default" not in param,
            }
            if param["type"] == "bool":
                args[key]["negative_flag"] = "--no-" + key.replace("_", "-")
        commands[name] = dict(spec, inputs=args, node="Comfy3D_" + name)
        if name in ("kimodo", "transition"):
            commands[name]["units"] = {
                "motion.bvh": "cm",
                "motion.npz": "m",
                "motion-data.json": "m",
                "up_axis": "Y",
                "bvh_to_meters": 0.01,
            }
    return {
        "scope": "client_catalog",
        "live_checked": False,
        "transport": ["direct", "ssh"],
        "commands": {
            "version": "installed build",
            "config": "resolved settings, alias redacted",
            "doctor": "passive gateway check",
            "recent": "local submission IDs",
            "voice": "voice create DIR --from-takes NEUTRAL.wav STRONG.wav SOFT.wav or "
                     "voice create DIR --reference WAV --reference-text TEXT [--language ko|en] "
                     "saves one profile offline. Use speech TEXT --profile DIR to reuse it.",
            "status": "status ID [--wait SECONDS] returns latest status, including failed or still running",
            "fetch": "fetch ID [--timeout SECONDS] [--out DIR]",
            "gallery": "gallery --root DIR [--listen-port PORT] starts a foreground local viewer. Run gallery --setup once.",
        },
        "tasks": commands,
        "submit_options": {
            "--submit-only": "return after acceptance",
            "--request-id": "32 lowercase hex characters",
            "--gpu-wait": "seconds to retry a busy GPU during preparation only, default 0. "
                          "Worker assignment has a separate server limit. Never replay a submission.",
            "--timeout": "job wait in seconds, default 600 on submit or 3600 on fetch",
            "--out": "local parent directory, default ./comfy-bridge-results",
        },
        "max_upload_bytes": MAX_FILE,
        "examples_only": [
            "workflows/3d/trellis-native.json", "workflows/3d/segment-geosam2.json",
            "workflows/3d/speech-reference.json",
            "workflows/3d/kimodo-pose.json",
        ],
    }


def _texture(value):
    return MESH_INPUTS["texture"]["aliases"].get(value, value)


def _tilt(value):
    if value == "auto":
        return value
    try:
        return int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected auto or an integer from 0 to 60") from None


def add_inputs(parser, task):
    inputs = TASKS[task]["inputs"]
    for name, spec in inputs.items():
        kwargs = {}
        flag = "default" in spec or "required_flag" in spec
        if "default" in spec:
            kwargs["default"] = spec["default"]
        if task in ("trellis", "multiview") and (
            name in ("resolution", "atlas", "faces", "texture_blend", "texture_seam_correction")
            or name in ULTRATEX_INPUTS
        ):
            # Distinguish omitted flags from explicit overrides and mode-specific controls.
            kwargs["default"] = None
        if task == "transition" and name in ("seed", "seconds", "prompt"):
            kwargs["default"] = None
        if task == "speech" and name in ("language", "takes"):
            # Resolve inherited language and the conditional take count after parsing the reference.
            kwargs["default"] = None
        if task == "segment" and name in ("view", "split"):
            # Distinguish explicit --view 0 and --no-split from engine-specific defaults.
            kwargs["default"] = None
        if spec.get("required_flag"):
            kwargs["required"] = True
        if "choices" in spec:
            kwargs["choices"] = spec["choices"]
        if spec["type"] == "bool":
            kwargs["action"] = argparse.BooleanOptionalAction
        elif name == "texture":
            kwargs["type"] = _texture
        elif name == "texture_tilt":
            # Explicit auto requires support. Omission can use a legacy worker.
            kwargs.update(type=_tilt, metavar="DEGREES|auto", default=None)
        else:
            kwargs["type"] = {"int": int, "float": float}.get(spec["type"], str)
        if "min" in spec:
            kwargs["help"] = (
                f"{spec['min']} to {spec['max']}" if "max" in spec else f"Minimum {spec['min']:f}"
            )
        if "extensions" in spec:
            kwargs["help"] = ", ".join(spec["extensions"]) + (
                " or a completed " + "/".join(spec["job_types"]) + " ID"
                if "job_types" in spec
                else ""
            )
        if "help" in spec:
            kwargs["help"] = (spec["help"] + " " + kwargs.get("help", "")).strip()
        if spec.get("default") is not None and not (task == "segment" and name == "split"):
            summary = kwargs.get("help", "")
            default = repr(spec["default"])
            if "default_with_reference" in spec:
                default += f" for casting, {spec['default_with_reference']} with --profile or --reference"
            if task == "transition" and name in ("seed", "seconds", "prompt"):
                default += " for Kimodo only"
            if task in ("trellis", "multiview") and name in ("resolution", "atlas", "faces"):
                default += " without --quality"
            kwargs["help"] = (summary + " (default " + default + ")").strip()
        parser.add_argument("--" + name.replace("_", "-") if flag else name, **kwargs)
    parser.epilog = " ".join(TASKS[task].get("rules", []))
    if task in ("trellis", "multiview", "gemx", "segment", "speech", "kimodo"):
        # Keep the example copyable even when argparse would split --submit-only.
        parser.formatter_class = argparse.RawDescriptionHelpFormatter
        examples = TASKS[task]["examples"]
        parser.epilog = "\n".join(textwrap.fill(rule, width=78, break_on_hyphens=False)
                                  for rule in TASKS[task]["rules"])
    if task == "trellis":
        parser.description = (
            "For facial features or fine patterns on gear, try a 2K texture atlas\n"
            + examples["character_or_fine_detail"]
        )
    elif task == "multiview":
        parser.description = (
            "TRELLIS.2 (default), front and back\n" + examples["trellis_front_back"]
            + "\nTRELLIS.2, four views\n" + examples["trellis_four"]
            + "\nPixal3D, one image\n" + examples["pixal3d_single"]
            + "\nPixal3D, front and back\n" + examples["pixal3d_front_back"]
            + "\nUse both images for UltraTex too\n" + examples["trellis_front_back_ultratex"]
        )
    elif task == "kimodo":
        parser.description = "Generate motion with Kimodo 1.2\n" + "\n".join(examples.values())
    elif task == "gemx":
        parser.description = "Extract motion from a single-person video with GEM-X\n" + examples["video"]
    elif task == "speech":
        parser.description = "Generate dialogue takes with ZONOS3-Small\n" + "\n".join(examples.values())
    elif task == "segment":
        parser.description = (
            "Automatic CPU shape segmentation (default)\n" + examples["cpu_shape"]
            + "\nProcess a part from an earlier split\n" + examples["cpu_shape_part"]
            + "\nGeoSAM2 with points on a rendered view\n" + examples["geosam2"]
        )


def _node_input(node, name):
    inputs = node.get("input") if isinstance(node, dict) else None
    if isinstance(inputs, dict):
        for section in ("optional", "required"):
            fields = inputs.get(section)
            if isinstance(fields, dict) and name in fields:
                field = fields[name]
                if isinstance(field, list) and field:
                    options = field[1] if len(field) > 1 else {}
                    if isinstance(options, dict):
                        return field[0], options
                break
    return None, {}


def check_face_support(node, target, quality=None):
    """Reject unsupported targets or presets before uploading any files."""
    kind, bounds = _node_input(node, "faces")
    lo, hi = bounds.get("min", target), bounds.get("max", target)
    if not (
        kind == "INT"
        and type(lo) in (int, float)
        and type(hi) in (int, float)
        and lo <= target <= hi
    ):
        raise BridgeError(
            "NODE_INCOMPATIBLE",
            f"The worker does not advertise support for a target of {target} triangles. "
            "Update the worker to support the selected triangle target.",
            field="faces",
            exit_code=3,
        )
    if quality is None:
        return
    kind, options = _node_input(node, "quality")
    choices = options.get("options") if kind == "COMBO" else kind
    if kind == "STRING" or (isinstance(choices, list) and quality in choices):
        return
    raise BridgeError(
        "NODE_INCOMPATIBLE",
        f"The worker does not advertise the {quality} preset. "
        "Update the worker to support the selected preset.",
        field="quality",
        exit_code=3,
    )


def check_shape_support(node):
    """Reject legacy GeoSAM2-only workers before uploading a GLB."""
    for key in ("file", "part"):
        if _node_input(node, key)[0] != "STRING":
            raise BridgeError(
                "NODE_INCOMPATIBLE",
                "Update the worker to run automatic CPU shape segmentation. "
                "This segment node does not advertise the " + key + " input.",
                field=key,
                exit_code=3,
            )


def check_pose_support(node, params):
    for key, expected in (("reference", "STRING"), ("reference_frame", "INT"), ("at", "FLOAT"),
                          ("prepare", "INT"), ("recover", "INT")):
        if key in params and _node_input(node, key)[0] != expected:
            raise BridgeError("NODE_INCOMPATIBLE", "Update the Kimodo worker to use motion references.",
                              field=key, exit_code=3)


def check_reference_support(node):
    """Do not upload a voice sample unless the worker accepts the pair."""
    for key in ("reference", "reference_text"):
        if _node_input(node, key)[0] != "STRING":
            raise BridgeError(
                "NODE_INCOMPATIBLE",
                "Update the speech worker to use --reference and --reference-text.",
                field=key,
                exit_code=3,
            )


def prepare_texture(node, params):
    """Check modes before upload. Legacy auto could silently run UltraTex."""
    for key in ("texture", *ULTRATEX_INPUTS):
        spec = MESH_INPUTS[key]
        kind, options = _node_input(node, key)
        if key == "texture" and params[key] in MV_TEXTURE_MODES:
            choices = options.get("options") if kind == "COMBO" else kind
            if not isinstance(choices, list) or "mv-adapter" not in choices:
                raise BridgeError(
                    "NODE_INCOMPATIBLE",
                    "The worker does not advertise MV-Adapter. Update the worker or select "
                    "--texture native to keep the mesh material.",
                    field=key,
                    exit_code=3,
                )
            if _node_input(node, "texture_seam_correction")[0] != "BOOLEAN":
                raise BridgeError(
                    "NODE_INCOMPATIBLE",
                    "The worker does not advertise MV-Adapter seam correction. "
                    "Update the worker before using auto or mv-adapter.",
                    field="texture_seam_correction",
                    exit_code=3,
                )
            blend, details = _node_input(node, "texture_blend")
            supported = details.get("options") if blend == "COMBO" else blend
            if not isinstance(supported, list) or params["texture_blend"] not in supported:
                raise BridgeError(
                    "NODE_INCOMPATIBLE",
                    "The worker does not advertise the requested MV-Adapter blend. "
                    "Update the worker before using auto or mv-adapter.",
                    field="texture_blend",
                    exit_code=3,
                )
        if key == "texture_tilt" and key not in params:
            lo = options.get("min", 0)
            auto = params["texture"] == "ultratex" and type(lo) in (int, float) and lo <= -1
            params[key] = spec["default"] if auto else INACTIVE_TILT
        value = params[key]
        legacy_default = INACTIVE_TILT if key == "texture_tilt" else spec["default"]
        if key != "texture" and value == legacy_default and not any(
            isinstance(fields, dict) and key in fields for fields in node["input"].values()
        ):
            del params[key]
            continue
        if spec["type"] == "int":
            # Only send the auto sentinel to workers which explicitly support it.
            wire_value = -1 if value == "auto" else value
            lo = options.get("min", 0)
            hi = options.get("max", wire_value)
            if (
                kind == "INT"
                and type(lo) in (int, float)
                and type(hi) in (int, float)
                and lo <= wire_value <= hi
            ):
                params[key] = wire_value
                continue
        else:
            choices = options.get("options") if kind == "COMBO" else kind
            if kind == "STRING" or (isinstance(choices, list) and value in choices):
                continue
        raise BridgeError(
            "NODE_INCOMPATIBLE",
            f"The worker does not advertise support for --{key.replace('_', '-')} {value}. "
            "Update the worker to support the selected texture settings.",
            field=key,
            exit_code=3,
        )


def check_size_support(node, limit):
    """A hard limit must never be silently ignored by an older worker."""
    kind, bounds = _node_input(node, "max_size_mb")
    lo, hi = bounds.get("min", limit), bounds.get("max", limit)
    if not (
        kind == "FLOAT"
        and type(lo) in (int, float)
        and type(hi) in (int, float)
        and lo <= limit <= hi
    ):
        raise BridgeError(
            "NODE_INCOMPATIBLE",
            f"The worker does not advertise support for a {limit:g} MB GLB limit.",
            field="max_size_mb",
            exit_code=3,
        )


def parts_file(name):
    path = Path(name)
    try:
        if not path.is_file() or path.stat().st_size > 512 * 1024:
            invalid("Supply a parts JSON file up to 512 KiB.")
        rows = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        invalid("Cannot read parts JSON.")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 32:
        invalid("Use 1 to 32 named parts.")
    seen = {"unclassified"}
    for row in rows:
        if not isinstance(row, dict) or set(row) - {
            "name",
            "positive_points",
            "negative_points",
        }:
            invalid("Bad part properties.")
        name = row.get("name")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9._-]{0,63}", name)
            or name.lower() in seen
        ):
            invalid("Each part needs a unique ASCII name starting with a letter.")
        seen.add(name.lower())
        for key in ("positive_points", "negative_points"):
            pts = row.get(key, [])
            if (
                not isinstance(pts, list)
                or len(pts) > 64
                or (key == "positive_points" and not pts)
            ):
                invalid(
                    "Use 1 to 64 positive points and up to 64 negative points per part."
                )
            for point in pts:
                if (
                    not isinstance(point, list)
                    or len(point) != 2
                    or any(type(v) is not int or not 0 <= v < 1024 for v in point)
                ):
                    invalid("Use integer [x,y] pixels from 0 to 1023.")
    return json.dumps(rows, allow_nan=False, separators=(",", ":"))


def validate(args):
    params, uploads, dependencies = {}, {}, {}
    preset = {}
    inputs = TASKS[args.cmd]["inputs"]
    if args.cmd == "speech":
        if args.profile is not None:
            if args.reference is not None or args.reference_text is not None:
                invalid("Omit --reference and --reference-text when using --profile.", "profile")
            language, transcript, audio = load_profile(args.profile)
            if args.language is not None and args.language != language:
                invalid(f"This profile uses {language}. Omit --language or use a matching profile.", "language")
            params.update(language=language, reference_text=transcript)
            uploads["reference"] = audio
        elif args.language is None:
            params["language"] = inputs["language"]["default"]
        if (args.reference is None) != (args.reference_text is None):
            missing = "reference" if args.reference is None else "reference_text"
            invalid("Supply --reference and --reference-text together or omit both.", missing)
        if args.reference == "":
            invalid("Supply a WAV file for --reference.", "reference")
        if args.takes is None:
            guided = args.profile is not None or args.reference is not None
            params["takes"] = inputs["takes"]["default_with_reference" if guided else "default"]
    if args.cmd == "segment":
        if args.parts is not None:
            if args.part:
                invalid("Use --part only for automatic CPU segmentation. Omit it with --parts.", "part")
            if not JOB_ID.fullmatch(args.source):
                invalid("GeoSAM2 needs a completed views ID with --parts. Omit --parts for a GLB.", "source")
            params["context_id"] = args.source
            dependencies[args.source] = ["views"]
            params["split"] = bool(args.split)
            inputs = {key: inputs[key] for key in ("parts", "view")}
        else:
            if args.view is not None:
                invalid("--view requires a views ID and --parts for GeoSAM2.", "view")
            if args.split is False:
                invalid("CPU shape segmentation always exports part GLBs. Omit --no-split.", "split")
            params["split"] = inputs["split"]["default"]
            inputs = {"source": GLB, "part": PART}
    if args.cmd in ("trellis", "multiview") and args.quality is not None:
        constraints = TASKS[args.cmd]["constraints"]
        if args.cmd == "multiview":
            constraints = constraints["by_engine"][args.engine]
        preset = constraints["quality_defaults"][args.quality]
    for key, spec in inputs.items():
        value = getattr(args, key)
        if args.cmd == "kimodo" and value is None:
            continue
        if args.cmd == "speech":
            if value is None or spec.get("client_only"):
                continue
            if "max_chars" in spec:
                check_speech_text(key, value)
        if key in ULTRATEX_INPUTS and value is not None and args.texture != "ultratex":
            invalid(f"--{key.replace('_', '-')} {value} requires --texture ultratex.", key)
        if key == "texture_blend" and args.texture not in MV_TEXTURE_MODES:
            if value is not None:
                invalid("--texture-blend requires --texture auto or --texture mv-adapter.", key)
            continue
        if key == "texture_seam_correction" and args.texture not in MV_TEXTURE_MODES:
            if value is not None:
                flag = "--texture-seam-correction" if value else "--no-texture-seam-correction"
                invalid(f"{flag} requires --texture auto or --texture mv-adapter.", key)
            continue
        if args.cmd == "segment" and key == "view" and value is None:
            value = spec["default"]
        if key == "texture_tilt" and value is None:
            # Resolve with the worker schema in prepare_texture, before uploading.
            continue
        if value is None and args.cmd in ("trellis", "multiview"):
            value = preset.get(key, spec["default"])
            if value is None:
                continue
        if args.cmd == "transition" and key in ("seed", "seconds", "prompt"):
            if value is None:
                value = spec["default"]
            elif args.engine == "motionbricks":
                raise BridgeError(
                    "INVALID_INPUT",
                    f"MotionBricks chooses the duration and ignores --{key}. Use Kimodo for --prompt, --seconds or --seed.",
                    next_command="comfy-bridge transition --help",
                    field=key,
                )
        if key == "max_size_mb":
            if not math.isfinite(value) or value < spec["min"]:
                invalid("--max-size-mb requires a finite decimal MB limit of at least one byte.", key)
        elif (
            "min" in spec
            and value not in spec.get("special_values", ())
            and not spec["min"] <= value <= spec["max"]
        ):
            invalid(f"{key} must be from {spec['min']} to {spec['max']}.", key)
        if (
            "max_chars" in spec
            and (value or "default" not in spec)
            and (not value.strip() or len(value) > spec["max_chars"])
        ):
            invalid(f"{key} must contain 1 to {spec['max_chars']} characters.", key)
        if spec["type"] == "json_file":
            value = parts_file(value)
        if spec["type"] == "job_id":
            dependencies[check_id(value)] = spec["job_types"]
        if spec["type"] == "source":
            field = "file" if key == "source" else key
            if value == "" and "default" in spec:
                params[field] = ""
                continue
            if "job_types" in spec and JOB_ID.fullmatch(value):
                dependencies[value] = spec["job_types"]
                params[field] = value
            else:
                upload = Path(value)
                if (
                    upload.suffix.lower() not in spec["extensions"]
                    or not upload.is_file()
                ):
                    invalid(
                        "Select an existing input file of type "
                        + ", ".join(spec["extensions"])
                        + "."
                    )
                if not 0 < upload.stat().st_size <= MAX_FILE:
                    invalid("The input must be nonempty and at most 511 MiB.")
                uploads[field] = check_reference(upload) if key == "reference" else upload
            continue
        params[key] = value
    if args.cmd == "multiview":
        if args.engine == "trellis" and len(uploads) < 2:
            invalid("TRELLIS.2 multiview needs front and at least one of --left, --back or --right. "
                    "For one image use comfy-bridge trellis FRONT, or select --engine pixal3d explicitly.")
        if len({path.resolve() for path in uploads.values()}) != len(uploads):
            invalid("Use a distinct image for each direction.")
        if args.engine == "pixal3d" and params["resolution"] != 1024:
            invalid("Pixal3D requires --resolution 1024.", "resolution")
        if args.engine == "trellis" and args.fov != 20:
            invalid("--fov is only supported by Pixal3D.", "fov")
    if args.cmd == "kimodo":
        if "reference" not in params and any(k in params for k in ("reference_frame", "at", "prepare", "recover")):
            invalid("Select a completed motion with --reference before setting poses.", "reference")
        if ("reference_frame" in params) != ("at" in params) or (
            "at" not in params and ("prepare" in params or "recover" in params)
        ):
            invalid("Use --reference-frame and --at together for a timed pose.", "reference_frame")
        if "at" in params:
            frame, count = round(args.at * 30), round(args.seconds * 30)
            if args.at >= args.seconds or frame >= count:
                invalid("The target must round to a frame inside the output.", "at")
            if args.prepare is not None and frame < 9:
                invalid("Leave at least 9 frames before the target for --prepare.", "prepare")
            if args.recover is not None and count - 1 - frame < 9:
                invalid("Leave at least 9 frames after the target for --recover.", "recover")
    if args.cmd == "transition" and 0 < params["seconds"] < 0.4:
        invalid("Use 0.4 to 6 seconds for Kimodo or omit --seconds.", "seconds")
    if args.cmd in ("rig", "views", "segment") and args.part:
        if args.cmd == "rig" and args.mode == "weights":
            invalid(
                "A split part has no bound skin. Use --mode auto or omit --part.",
                "part",
            )
        if not dependencies or not re.fullmatch(
            r"[a-zA-Z][a-zA-Z0-9._-]{0,63}", args.part
        ):
            invalid("--part requires a split segment ID and a valid part name.", "part")
        dependencies[args.source] = ["segment"]
    if args.cmd == "rig" and dependencies and not args.part:
        dependencies[args.source] = (
            ["rig"] if args.mode == "weights" else GLB["job_types"]
        )
    return params, uploads, dependencies
