"""Bound a generated GLB, keeping a single, standard glTF 2.0 PBR artifact.

No GPU, external paths from the GLB, or implicit extension dependencies.
The input is an already measured static worker export, never an uploaded file.
"""
import copy
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path
import struct
import subprocess


class SizeBudgetError(ValueError):
    def __init__(self, budget, reason):
        self.budget = budget
        super().__init__(f"SIZE_LIMIT_UNREACHABLE: {budget['max_bytes']} bytes. {reason}")


def byte_limit(value):
    if type(value) not in (int, float) or not 0.000001 <= value <= 1000000:
        raise ValueError("max_size_mb must be a finite number from 0.000001 to 1000000 decimal MB")
    return int(Decimal(str(value)) * 1000000)


def _atlas(metrics):
    return max((max(size) for size in metrics.get("texture_sizes", []) if size), default=None)


def _parts(path, doc):
    raw = path.read_bytes()
    offset = 28 + struct.unpack_from("<I", raw, 12)[0]
    if (len(doc["buffers"]) != 1 or raw[offset - 4:offset] != b"BIN\0" or
            any(v.get("buffer", 0) for v in doc["bufferViews"])):
        raise ValueError("Expected one embedded buffer")
    parts = []
    for view in doc["bufferViews"]:
        start = offset + view.get("byteOffset", 0)
        part = raw[start:start + view["byteLength"]]
        if len(part) != view["byteLength"]:
            raise ValueError("Truncated buffer view")
        parts.append(part)
    return parts


def _pack(doc, parts):
    chunks, offset = [], 0
    for view, data in zip(doc["bufferViews"], parts, strict=True):
        view.update(byteOffset=offset, byteLength=len(data))
        chunks.extend((data, b"\0" * (-len(data) % 4)))
        offset += (len(data) + 3) & ~3
    doc["buffers"][0]["byteLength"] = offset
    meta = json.dumps(doc, separators=(",", ":"), allow_nan=False).encode()
    meta += b" " * (-len(meta) % 4)
    return b"".join([struct.pack("<4sIII4s", b"glTF", 2, 28 + len(meta) + offset, len(meta), b"JSON"),
                     meta, struct.pack("<I4s", offset, b"BIN\0"), *chunks])


def _editable(doc, index):
    a = doc["accessors"][index]
    vi = a["bufferView"]
    v = doc["bufferViews"][vi]
    return (not a.get("sparse") and not a.get("normalized") and not v.get("byteStride") and
            sum(x.get("bufferView") == vi for x in doc["accessors"] + doc.get("images", [])) == 1)


def _assign(doc, parts, index, data):
    a = doc["accessors"][index]
    a.update(byteOffset=0, count=len(data))
    if data.dtype.kind == "u":
        a["componentType"] = {2: 5123, 4: 5125}[data.itemsize]
    if "min" in a:
        a["min"] = data.min(axis=0).reshape(-1).tolist()
    if "max" in a:
        a["max"] = data.max(axis=0).reshape(-1).tolist()
    parts[a["bufferView"]] = data.tobytes()


def _simplify(doc, parts, arr, target):
    import numpy as np
    if (len(doc["meshes"]) != 1 or len(doc["meshes"][0]["primitives"]) != 1 or
            doc.get("skins") or doc.get("animations") or doc.get("extensionsUsed")):
        raise ValueError("Cannot safely simplify complex geometry")
    p = doc["meshes"][0]["primitives"][0]
    attrs = p["attributes"]
    if (p.get("targets") or "TEXCOORD_0" not in attrs or "indices" not in p or
            not all(_editable(doc, k) for k in [p["indices"], *attrs.values()])):
        raise ValueError("Unsupported geometry or UV layout")
    xy = arr(attrs["TEXCOORD_0"]).astype("<f4")
    xyz = arr(attrs["POSITION"]).astype("<f4")
    idx = arr(p["indices"]).astype("<u4")
    payload = struct.pack("<III", len(xyz), idx.size, target * 3) + xyz.tobytes() + xy.tobytes() + idx.tobytes()
    proc = subprocess.run(["node", str(Path(__file__).with_name("mesh_simplify.mjs"))],
                          input=payload, capture_output=True, check=True, timeout=45)
    result = np.frombuffer(proc.stdout, dtype="<u4")
    if result.size % 3 or result.size < 3000 or result.size >= idx.size or result.max() >= len(xyz):
        raise ValueError("Cannot reach the target without breaking UV seams, borders or the 1000-triangle floor")
    used, mapped = np.unique(result, return_inverse=True)
    for index in attrs.values():
        _assign(doc, parts, index, arr(index)[used])
    _assign(doc, parts, p["indices"], mapped.astype("<u2" if len(used) <= 65535 else "<u4"))


def _check_topology(before, after):
    if before["uv_primitives"] != after["uv_primitives"] or after["degenerate_triangles"] > before["degenerate_triangles"]:
        raise ValueError("Simplification lost UVs or added degenerate triangles")
    for k in ("boundary_edges", "nonmanifold_edges", "duplicate_face_excess", "inconsistent_winding_edges"):
        if after["surface_review"][k] > before["surface_review"][k]:
            raise ValueError(f"Simplification increased {k}")


def _images(doc, parts):
    from PIL import Image
    # JPEG only for opaque base color. Packed linear PBR channels and alpha stay in PNG.
    colors = set()
    for mat in doc.get("materials", []):
        tex = mat.get("pbrMetallicRoughness", {}).get("baseColorTexture")
        if tex and mat.get("alphaMode", "OPAQUE") == "OPAQUE":
            colors.add(doc["textures"][tex["index"]]["source"])
    for i, entry in enumerate(doc.get("images", [])):
        view = entry["bufferView"]
        if sum(x.get("bufferView") == view for x in doc["accessors"] + doc["images"]) != 1:
            raise ValueError("Shared texture data cannot be rewritten safely")
        with Image.open(BytesIO(parts[view]), formats=("PNG", "JPEG")) as src:
            if src.mode not in ("RGB", "RGBA", "L", "LA"):
                raise ValueError("Unsupported generated texture format")
            yield view, src.copy(), i in colors and ("A" not in src.mode or src.getchannel("A").getextrema() == (255, 255))


def _encode(picture, jpeg=False):
    result = BytesIO()
    if jpeg:
        # Avoid libjpeg's finite optimized-output buffer on noisy 4:4:4 maps.
        picture.convert("RGB").save(result, "JPEG", quality=93, subsampling=0)
    else:
        picture.save(result, "PNG", compress_level=7)
    return result.getvalue()


def _texture_candidate(doc, parts, images, level, check):
    from PIL import Image
    # Resample directly from the master to avoid accumulating resize artifacts.
    candidate, data = copy.deepcopy(doc), parts[:]
    for i, (view, pic, opaque) in enumerate(images):
        check()
        reduced = pic
        if max(pic.size) > level:
            dims = tuple(max(1, round(n * level / max(pic.size))) for n in pic.size)
            reduced = pic.resize(dims, Image.Resampling.LANCZOS)
        if opaque or reduced is not pic:
            encoded = _encode(reduced, opaque)
            if len(encoded) < len(data[view]):
                data[view] = encoded
                candidate["images"][i]["mimeType"] = "image/jpeg" if opaque else "image/png"
    return candidate, data


def _fit(path, metrics, budget, check):
    from mesh_metrics import load, measure
    cap = budget["max_bytes"]
    doc, arr = load(path)
    # load() reads accessors through its original document; leave that document immutable.
    doc = copy.deepcopy(doc)
    parts = _parts(path, doc)
    images = list(_images(doc, parts))
    for mesh in doc["meshes"]:
        for p in mesh["primitives"]:
            index = p.get("indices")
            if index is not None and _editable(doc, index) and doc["accessors"][index]["componentType"] == 5125:
                data = arr(index)
                if data.max() < 65535:
                    _assign(doc, parts, index, data.astype("<u2"))
    for i, (view, pic, _) in enumerate(images):
        check()
        if doc["images"][i]["mimeType"] == "image/png":
            data = _encode(pic)
            if len(data) < len(parts[view]):
                parts[view] = data
    raw = _pack(doc, parts)
    budget["steps"].append("lossless")
    budget["lossless_bytes"] = len(raw)
    original_doc, original_parts = doc, parts
    largest = _atlas(metrics)
    if len(raw) > cap and images:
        budget["steps"].append("textures")
        geometry_bytes = len(raw) - sum(len(parts[v]) for v, _, _ in images)
        levels = [largest] + [n for n in (2048, 1536, 1024, 768, 512, 384, 256, 128) if n < largest]
        for level in (levels[-1:] if geometry_bytes >= cap else levels):
            doc, parts = _texture_candidate(original_doc, original_parts, images, level, check)
            raw = _pack(doc, parts)
            if len(raw) <= cap:
                break
    if len(raw) > cap:
        budget["steps"].append("geometry")
        master = doc
        master_parts = parts
        previous = metrics["triangles"]
        for _ in range(5):
            check()
            budget["smallest_candidate_bytes"] = min(len(raw), budget.get("smallest_candidate_bytes", len(raw)))
            target = max(1000, int(previous * cap / len(raw) * .94))
            if target >= previous:
                break
            doc, parts = copy.deepcopy(master), master_parts[:]
            _simplify(doc, parts, arr, target)
            raw = _pack(doc, parts)
            budget["smallest_candidate_bytes"] = min(len(raw), budget["smallest_candidate_bytes"])
            if len(raw) <= cap:
                break
            previous = target
        if len(raw) <= cap and images:
            # Crossing the 16-bit index threshold may free substantial texture space.
            restored, basis = copy.deepcopy(doc), parts[:]
            restored["images"] = original_doc["images"]
            for view, _, _ in images:
                basis[view] = original_parts[view]
            for level in reversed(levels[:-1]):
                larger, data = _texture_candidate(restored, basis, images, level, check)
                candidate = _pack(larger, data)
                if len(candidate) > cap:
                    break
                doc, raw = larger, candidate
    if len(raw) > cap:
        raise ValueError(f"Smallest candidate still exceeds the cap ({budget['smallest_candidate_bytes']} bytes). Try a higher limit.")
    check()
    temp = path.with_suffix(".bounded.glb")
    try:
        temp.write_bytes(raw)
        verified, after = measure(temp)
        if verified.get("materials") != doc.get("materials") or verified.get("textures") != doc.get("textures"):
            raise ValueError("Material assignments changed")
        _check_topology(metrics, after)
        if "cleanup" in metrics:
            after["cleanup"] = metrics["cleanup"]
        if temp.stat().st_size != len(raw) or len(raw) > cap:
            raise ValueError("Size verification failed")
        check()
        temp.replace(path)
        return after
    finally:
        temp.unlink(missing_ok=True)


def fit_size(path, metrics, max_size_mb=None, check=lambda: None):
    size = path.stat().st_size
    cap = byte_limit(max_size_mb) if max_size_mb is not None else None
    budget = dict(max_size_mb=max_size_mb, max_bytes=cap, original_bytes=size, final_bytes=size,
                  original_triangles=metrics["triangles"], final_triangles=metrics["triangles"],
                  original_atlas=_atlas(metrics), final_atlas=_atlas(metrics), steps=[], met=True)
    if cap is None or size <= cap:
        return budget, metrics
    budget.update(met=False, final_bytes=None, final_triangles=None, final_atlas=None)
    try:
        after = _fit(path, metrics, budget, check)
    except (ValueError, OSError, IndexError, KeyError, struct.error, subprocess.SubprocessError) as exc:
        raise SizeBudgetError(budget, str(exc)) from exc
    budget.update(met=True, final_bytes=path.stat().st_size, final_triangles=after["triangles"],
                  final_atlas=_atlas(after))
    return budget, after
