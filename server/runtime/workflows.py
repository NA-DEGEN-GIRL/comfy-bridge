"""Portable API graphs and small, editable UI workflows."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "runs/user/default/workflows/Comfy3D"
API = ROOT / "workflows"
PROMPT = "A person walks forward at a relaxed pace."
PAINT = dict(texture="auto", texture_refs="front", texture_views=6, texture_tilt=-1, texture_seam_correction=True, texture_blend="front")
DATA = {
    "08 Matched Views to GLB": (
        "multiview",dict(front="",left="",back="",right="",engine="trellis",resolution=0,fov=20.0,seed=42),
        "**TRELLIS.2 (default)** needs front and at least one other view. Front + back works. "
        "Leave missing directions blank. Match pose, scale and framing across files. "
        "Rectangles are centered in a square without stretching or cropping. TRELLIS.2 removes opaque backgrounds first. "
        "Left shows the subject’s left (90°), back 180°, right 270°.\n\n"
        "**Pixal3D** also accepts front alone. For multiple views use transparent PNGs or black backgrounds. "
        "Opaque rectangles require black borders. "
        "Pixal3D uses 1024 and accepts a custom FOV. Resolution 0 follows quality. Size cap 0 means unrestricted.",
    ),
    "09 Join Motions": (
        "transition",dict(from_id="",to_id="",engine="motionbricks",end_frame=-1,start_frame=0,placement="align",seconds=0.,prompt="",seed=42),
        "Enter two completed motion IDs. Keep both cut frames (count from 0). "
        "Use **align** for different clips or **world** for a gap in one clip.\n\n"
        "**MotionBricks** picks the length. Leave seconds at 0, prompt empty and seed at 42. "
        "For a prompt or fixed length choose **Kimodo 1.2** (0 means 1 s, or set 0.4–6 s). "
        "Check both joins in the gallery and transition-report.json.",
    ),
    "01 Image to GLB": (
        "trellis",
        dict(file="", resolution=0, atlas=0, seed=42),
        "Upload a photo or cutout. Zero resolution, atlas or faces follows quality. Default high uses 30,000 triangles, 1024 inference and a 1024 atlas. Size cap 0 means unrestricted.",
    ),
    "02 Text to Motion": (
        "kimodo",
        dict(prompt=PROMPT, seconds=3.0, steps=30, seed=42),
        "Start with an English action. Kimodo 1.2 defaults to 3 s, 30 steps, seed 42. "
        "Leave **reference** empty and unused pose controls at −1.\n\n"
        "A completed motion ID alone guides start, middle and end. To time one pose, use "
        "**reference_frame** (source, from 0) and **at** (new clip, seconds) together. "
        "Frame 49 at 1.9 s maps to output frame 57. A 3 s clip ends at frame 89.\n\n"
        "**prepare** and **recover** are optional source frames for the stance before and after. "
        "Review the pose and feet before retargeting.",
    ),
    "03 Video to Motion": (
        "gemx",
        dict(file="", camera="static", postprocess=True),
        "Upload a short video with one fully visible person. Choose static for a fixed camera. The NPZ contains world and camera motion.",
    ),
    "04 Rig GLB": (
        "rig",
        dict(file="", seed=42, beams=10),
        "Upload a self-contained static GLB. Inspect the generated rig and weights in Blender.",
    ),
    "05 Prepare Part Views": (
        "views",
        dict(file=""),
        "Upload a static GLB. Open Download results to copy the job ID and inspect the numbered 1024 px views.",
    ),
    "06 Segment Parts": (
        "segment",
        dict(context_id="", view=0, parts="[]"),
        "Upload a static GLB to **file** to split it automatically on the CPU. Leave context_id and parts empty. "
        "Download the grouped model and a GLB for each part.\n\n"
        "For **GeoSAM2**, leave file blank. Use a views ID from step 05, a view index and named points in 1024 px image coordinates.",
    ),
}
for folder in [WEB, API]:
    folder.mkdir(parents=True, exist_ok=True)
for name, (task, parameters, helptext) in DATA.items():
    mesh = task in ("trellis", "multiview")
    if mesh:
        helptext += (
            "\n\n**Texture**\n\nAuto normally uses MV-Adapter (front reference, 6 × 1024 px) and keeps "
            "native metalness and roughness. For MV-Adapter, front gives the front view priority. "
            "Select legacy to use the previous projection. Disable texture_seam_correction to skip seam correction independently. The atlas follows the mesh settings. If painting fails, "
            "auto keeps native materials with a warning. Choose mv-adapter to require it or native to skip it.\n\n"
            "Choose ultratex explicitly to use UltraTex and its controls. Only then can you select all references, "
            "10 cameras or a custom tilt. Tilt −1 is automatic, 0 is vertical, 1–60° is fixed."
        )
    kind = "Comfy3D_" + task
    note = (
        "### "
        + name[3:]
        + "\n\n"
        + helptext
        + "\n\nLeave **request_id** empty for a new job. Use **Download results** after processing."
    )
    graph = {
        "last_node_id": 2,
        "last_link_id": 0,
        "version": 0.4,
        "config": {},
        "groups": [],
        "links": [],
        "extra": {"ds": {"scale": 1, "offset": [70, 90]}},
        "nodes": [
            {
                "id": 1,
                "type": kind,
                "pos": [400, 180],
                "size": [490, 645 if task == "multiview" else 525 if task in ("transition", "kimodo") or mesh else 490 if task == "segment" else 315],
                "flags": {},
                "order": 0,
                "mode": 0,
                "inputs": [],
                "outputs": [{"name": "job_id", "type": "STRING", "links": None}],
                "properties": {"Node name for S&R": kind},
                "widgets_values": [*parameters.values(), ""] + ([0, "high", 0.0, *PAINT.values()] if mesh else [True, "", ""] if task == "segment" else ["", -1, -1.0, -1, -1] if task == "kimodo" else []),
            },
            {
                "id": 2,
                "type": "MarkdownNote",
                "pos": [40, 180],
                "size": [320, 750 if task == "multiview" else 540 if task == "kimodo" else 480 if mesh or task in ("segment", "transition") else 235],
                "flags": {},
                "order": 1,
                "mode": 0,
                "inputs": [],
                "outputs": [],
                "properties": {},
                "widgets_values": [note],
            },
        ],
    }
    (WEB / (name + ".json")).write_text(json.dumps(graph, indent=2) + "\n")
    if task == "segment":
        (API / "segment-geosam2.json").write_text(
            json.dumps({"1": {"class_type": kind, "inputs": dict(parameters, request_id="")}}, indent=2) + "\n"
        )
        parameters = dict(file="", part="", split=True)
    (API / (task + ".json")).write_text(
        json.dumps({"1": {"class_type": kind, "inputs": dict(parameters, request_id="", **(PAINT if mesh else {}))}}, indent=2) + "\n"
    )
