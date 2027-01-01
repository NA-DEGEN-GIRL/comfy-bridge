"""Automatic static GLB splitting. No rendering, prompts, or model weights."""

import hashlib
import json
from pathlib import Path
import sys
import time

import numpy as np

from gear_shape import segment
from shape_glb import Source


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def split(job):
    start = time.perf_counter()
    path = job / "input.glb"
    model = Source(path)
    labels, shape = segment(model.vertices, model.faces, limit=.46)
    if len(labels) != len(model.faces) or labels.min() < 1:
        raise ValueError("Incomplete shape labels")
    # Match the comparison gallery's numbering after inner-wall assignment.
    counts = np.bincount(labels)[1:]
    order = np.argsort(-counts, kind="stable") + 1
    remap = np.zeros(len(counts) + 1, dtype=np.int32)
    remap[order] = np.arange(1, len(order) + 1)
    labels = remap[labels]
    shape["counts"] = np.bincount(labels)[1:].tolist()
    label_path = job / "face-labels.npy"
    np.save(label_path, labels, allow_pickle=False)
    model.export(job / "generated.glb", labels)
    exports, parts = {}, []
    for i, faces in enumerate(shape["counts"], 1):
        name = f"part_{i:02d}"
        dest = job / f"part-{i:03d}.glb"
        model.export(dest, labels, only=i)
        exports[name] = {"filename": dest.name, "faces": faces}
        parts.append({"label": i, "name": name, "faces": faces})
    report = {
        "schema": "cpu-shape-v1", "engine": "cpu_shape", "shape": shape,
        "source_sha256": digest(path), "face_labels_sha256": digest(label_path),
        "source_faces": len(model.faces), "output_faces": sum(shape["counts"]),
        "parts": parts, "exports": exports, "unclassified_faces": 0,
        "geometry_changed": False, "cut_surfaces_filled": False, "semantic_review": "pending",
        "warnings": ["No clear shape boundary found. The mesh was kept as one part."] if len(parts) == 1 else [],
        "elapsed_seconds": round(time.perf_counter() - start, 4),
    }
    (job / "segment-report.json").write_text(json.dumps(report, indent=2, allow_nan=False))
    return report


if __name__ == "__main__":
    job = Path(sys.argv[1])
    try:
        split(job)
    except ValueError as exc:
        (job / "shape-error.json").write_text(json.dumps({"message": str(exc)[:360]}))
        raise
