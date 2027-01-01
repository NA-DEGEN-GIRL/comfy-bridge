"""Read static GLB triangles and split them without remeshing or rebaking.

The face order is depth-first active-scene order, then primitive and triangle
order. A part can contain multiple primitives so material slots stay intact.
Nothing referenced by an external URI is ever read.
"""
import json
from pathlib import Path
import struct

import numpy as np


_DTYPES = {5120: "i1", 5121: "u1", 5122: "<i2", 5123: "<u2", 5125: "<u4", 5126: "<f4"}
_WIDTHS = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4}


def _at(items, index):
    if type(index) is not int or not 0 <= index < len(items):
        raise ValueError("Invalid GLB resource index")
    return items[index]


def _read(path):
    raw = Path(path).read_bytes()
    magic, version, length, size, kind = struct.unpack_from("<4sIII4s", raw)
    if (magic, version, length, kind) != (b"glTF", 2, len(raw), b"JSON") or size % 4:
        raise ValueError("Expected a glTF 2.0 binary file")
    doc = json.loads(raw[20:20 + size])
    n, kind = struct.unpack_from("<I4s", raw, 20 + size)
    if kind != b"BIN\0" or n % 4 or 28 + size + n != length:
        raise ValueError("Expected a single embedded GLB binary chunk")
    buffers = doc["buffers"]
    if len(buffers) != 1 or "uri" in buffers[0] or not 0 <= n - buffers[0]["byteLength"] <= 3:
        raise ValueError("Expected one embedded buffer of the declared length")
    if doc["asset"]["version"] != "2.0" or doc.get("animations") or doc.get("skins"):
        raise ValueError("Use a static glTF 2.0 mesh without animation or a rig")
    for name in set(doc.get("extensionsUsed", [])) | set(doc.get("extensionsRequired", [])):
        if name in {"KHR_texture_transform", "EXT_texture_webp", "EXT_texture_avif", "KHR_texture_basisu"}:
            continue
        if name.startswith("KHR_materials_") and name != "KHR_materials_variants":
            continue
        raise ValueError(f"Unsupported GLB extension {name}. Export uncompressed static triangles")
    return doc, memoryview(raw)[28 + size:28 + size + buffers[0]["byteLength"]]


def _transform(node):
    if "matrix" in node:
        if any(key in node for key in ("translation", "rotation", "scale")):
            raise ValueError("A node cannot have both matrix and TRS transforms")
        mat = np.asarray(node["matrix"], dtype=float).reshape(4, 4).T
    else:
        mat = np.eye(4)
        q = np.asarray(node.get("rotation", [0, 0, 0, 1]), dtype=float)
        if q.shape != (4,) or not np.isclose(np.linalg.norm(q), 1., atol=1e-3):
            raise ValueError("Invalid rotation quaternion")
        x, y, z, w = q / np.linalg.norm(q)
        skew = np.array([[0, -z, y], [z, 0, -x], [-y, x, 0]])
        rotation = np.eye(3) + 2 * (w * skew + skew @ skew)
        mat[:3, :3] = rotation * np.asarray(node.get("scale", [1]*3), float).reshape(3)
        mat[:3, 3] = np.asarray(node.get("translation", [0]*3), float).reshape(3)
    if not np.isfinite(mat).all() or not np.array_equal(mat[3], [0, 0, 0, 1]):
        raise ValueError("Expected a finite affine transform")
    return mat


def _bake(attrs, world):
    """Flatten node transforms, with inverse-transpose normals and mirror parity."""
    linear = world[:3, :3]
    sign = np.linalg.slogdet(linear)[0]
    if sign == 0 or not np.isfinite(sign):
        raise ValueError("Cannot split a mesh with a singular transform")
    for key, width in (("POSITION", 3), ("NORMAL", 3), ("TANGENT", 4)):
        if key not in attrs:
            continue
        a = attrs[key]
        if a.shape[1] != width or a.dtype != np.dtype("<f4"):
            raise ValueError(f"Expected uncompressed float {key} vectors")
        if key == "POSITION":
            attrs[key] = a @ linear.T + world[:3, 3]
        elif not np.array_equal(linear, np.eye(3)):
            vector = a[:, :3] @ (np.linalg.inv(linear) if key == "NORMAL" else linear.T)
            length = np.linalg.norm(vector, axis=1, keepdims=True)
            vector /= np.where(length > 0, length, 1.)
            attrs[key] = vector if key == "NORMAL" else np.column_stack((vector, sign * a[:, 3]))
    return sign < 0


class Source:
    """World-space vertices and index triples with per-primitive source attributes."""

    def __init__(self, path):
        try:
            with np.errstate(over="raise", invalid="raise", divide="raise"):
                self.doc, self._bin = _read(path)
                self._load()
        except (KeyError, TypeError, IndexError, AttributeError, struct.error, ArithmeticError,
                np.linalg.LinAlgError, RecursionError) as exc:
            raise ValueError("Invalid or unsupported static GLB data") from exc

    def _view(self, index):
        v = _at(self.doc["bufferViews"], index)
        start, length = v.get("byteOffset", 0), v["byteLength"]
        if (v.get("buffer", 0) != 0 or v.get("extensions") or type(start) is not int
                or type(length) is not int or min(start, length - 1) < 0 or start + length > len(self._bin)):
            raise ValueError("Invalid or compressed GLB buffer view")
        return self._bin[start:start + length], v

    def _array(self, index):
        a = _at(self.doc["accessors"], index)
        if "sparse" in a or "bufferView" not in a:
            raise ValueError("Sparse or missing vertex buffers are unsupported")
        data, view = self._view(a["bufferView"])
        dtype, width = np.dtype(_DTYPES[a["componentType"]]), _WIDTHS[a["type"]]
        size = width * dtype.itemsize
        start, count, stride = a.get("byteOffset", 0), a["count"], view.get("byteStride", size)
        if (any(type(k) is not int for k in (start, count, stride)) or start < 0 or count <= 0
                or not size <= stride <= 252 or stride % dtype.itemsize
                or start + (count - 1) * stride + size > len(data)):
            raise ValueError("GLB accessor exceeds its buffer view or has an invalid stride")
        array = np.ndarray((count, width), dtype=dtype, buffer=data, offset=start,
                           strides=(stride, dtype.itemsize))
        if dtype.kind == "f" and not np.isfinite(array).all():
            raise ValueError("Non-finite vertex attribute")
        return array

    def _load(self):
        d = self.doc
        self._images = {}
        for image in d.get("images", []):
            if "uri" in image:
                if "bufferView" in image or not image["uri"].startswith("data:image/"):
                    raise ValueError("Export GLB with all texture images embedded")
            else:
                self._images[image["bufferView"]] = self._view(image["bufferView"])[0]
        roots = _at(d["scenes"], d.get("scene", 0)).get("nodes", [])
        stack = [(index, np.eye(4)) for index in reversed(roots)]
        seen, points, faces = set(), [], []
        self._primitives = []
        nv = nf = 0
        while stack:
            index, parent = stack.pop()
            node = _at(d["nodes"], index)
            if index in seen:
                raise ValueError("Scene contains a cycle or repeated node")
            seen.add(index)
            if "skin" in node or "weights" in node or node.get("extensions"):
                raise ValueError("Use static, uninstanced mesh nodes without skins or morphs")
            world = parent @ _transform(node)
            stack.extend((i, world) for i in reversed(node.get("children", [])))
            if "mesh" not in node:
                continue
            mesh = _at(d["meshes"], node["mesh"])
            for prim in mesh["primitives"]:
                if (prim.get("mode", 4) != 4 or prim.get("extensions") or prim.get("targets")
                        or "weights" in mesh):
                    raise ValueError("Use uncompressed triangle primitives without morph targets")
                if "material" in prim:
                    _at(d["materials"], prim["material"])
                attrs = {k: self._array(i) for k, i in prim["attributes"].items()}
                count = len(attrs["POSITION"])
                if any(len(a) != count or k.startswith(("JOINTS_", "WEIGHTS_")) for k, a in attrs.items()):
                    raise ValueError("Mismatched attribute lengths or skinning attributes")
                if "indices" in prim:
                    idx = self._array(prim["indices"])
                    if idx.shape[1] != 1 or idx.dtype.kind != "u" or idx.max() >= count:
                        raise ValueError("Invalid GLB triangle indices")
                else:
                    idx = np.arange(count)
                if idx.size % 3:
                    raise ValueError("Triangle index count must be a multiple of three")
                # Even a small input can repeat a large buffer across many scene nodes.
                if nv + count > 6_000_000 or nf + idx.size // 3 > 2_000_000:
                    raise ValueError("Expanded scene exceeds 6M vertices or 2M triangles")
                triangles = idx.reshape(-1, 3).astype(np.int64)
                if _bake(attrs, world):
                    triangles = triangles[:, [0, 2, 1]]
                if np.max(np.abs(attrs["POSITION"])) > np.finfo(np.float32).max:
                    raise ValueError("World coordinates exceed the GLB float range")
                points.append(attrs["POSITION"])
                faces.append(triangles + nv)
                self._primitives.append((prim, attrs, triangles, slice(nf, nf + len(triangles))))
                nv += count
                nf += len(triangles)
        if not nf:
            raise ValueError("The active GLB scene contains no triangles")
        self.vertices = np.concatenate(points)
        self.faces = np.concatenate(faces)

    def export(self, path, labels, only=None):
        """Write all groups or one selected 1-based group in source world space."""
        labels = np.asarray(labels)
        if labels.shape != (len(self.faces),) or labels.dtype.kind not in "iu" or labels.min() < 1:
            raise ValueError("Expected one positive integer label per input triangle")
        groups = np.unique(labels)
        if only is not None:
            if isinstance(only, bool) or not isinstance(only, (int, np.integer)) or only not in groups:
                raise ValueError("Requested part does not exist")
            groups = [only]
        writer = _Writer(self.doc, self._images)
        for group in groups:
            name = f"part_{group:02d}"
            parts = []
            for prim, attrs, triangles, span in self._primitives:
                selected = triangles[labels[span] == group]
                if not len(selected):
                    continue
                used, remapped = np.unique(selected.ravel(), return_inverse=True)
                p = dict(prim, attributes={})
                p["indices"] = writer.array(remapped.reshape(-1, 1),
                                            5123 if len(used) <= 65535 else 5125, "SCALAR", index=True)
                for key, array in attrs.items():
                    spec = self.doc["accessors"][prim["attributes"][key]]
                    p["attributes"][key] = writer.array(array[used], spec["componentType"], spec["type"],
                                                        normalized=spec.get("normalized", False),
                                                        bounds=key == "POSITION")
                parts.append(p)
            writer.doc["nodes"].append(dict(name=name, mesh=len(writer.doc["meshes"])))
            writer.doc["meshes"].append(dict(name=name, primitives=parts))
        writer.write(path)


class _Writer:
    """Build only the active, compact submeshes. Embedded texture bytes stay unchanged."""

    def __init__(self, source, images):
        keep = ("asset", "materials", "textures", "samplers", "extensionsUsed", "extensionsRequired")
        self.doc = {k: source[k] for k in keep if k in source}
        self.doc.update(scene=0, meshes=[], nodes=[], bufferViews=[], accessors=[])
        self.bin = bytearray()
        image_ids = {i: self.view(data) for i, data in images.items()}
        if "images" in source:
            self.doc["images"] = [dict(img, bufferView=image_ids[img["bufferView"]])
                                  if "bufferView" in img else img for img in source["images"]]

    def view(self, data, **options):
        views = self.doc["bufferViews"]
        views.append(dict(buffer=0, byteOffset=len(self.bin), byteLength=len(data), **options))
        self.bin.extend(data)
        self.bin.extend(b"\0" * (-len(self.bin) % 4))
        return len(views) - 1

    def array(self, values, component, kind, *, index=False, normalized=False, bounds=False):
        a = np.ascontiguousarray(values, dtype=_DTYPES[component])
        spec = dict(componentType=component, type=kind, count=len(a))
        if normalized:
            spec["normalized"] = True
        if bounds:
            spec.update(min=a.min(axis=0).tolist(), max=a.max(axis=0).tolist())
        options = dict(target=34963 if index else 34962)
        # Every vertex attribute must start on a four-byte boundary, including RGB8.
        if not index and a.strides[0] % 4:
            row = a.view("u1").reshape(len(a), -1)
            a = np.pad(row, ((0, 0), (0, -row.shape[1] % 4)))
            options["byteStride"] = a.shape[1]
        spec["bufferView"] = self.view(a.tobytes(), **options)
        self.doc["accessors"].append(spec)
        return len(self.doc["accessors"]) - 1

    def write(self, path):
        self.doc["scenes"] = [dict(nodes=list(range(len(self.doc["nodes"]))))]
        self.doc["buffers"] = [dict(byteLength=len(self.bin))]
        meta = json.dumps(self.doc, separators=(",", ":"), allow_nan=False).encode()
        meta += b" " * (-len(meta) % 4)
        header = struct.pack("<4sIII4s", b"glTF", 2, 28 + len(meta) + len(self.bin), len(meta), b"JSON")
        with Path(path).open("wb") as out:
            out.write(header)
            out.write(meta)
            out.write(struct.pack("<I4s", len(self.bin), b"BIN\0"))
            out.write(self.bin)
