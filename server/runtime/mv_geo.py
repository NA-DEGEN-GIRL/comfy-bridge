"""Orthographic controls and original-UV colour projection for fixed, bridge-generated meshes."""

import ctypes as ct
from pathlib import Path
from time import perf_counter
import os
from PIL import Image
import numpy as np
from mesh_metrics import load
from scipy.spatial import cKDTree
from scipy.ndimage import distance_transform_edt

lib = ct.CDLL(str(Path(__file__).resolve().parent / "vendor/mv-adapter/raster.so"))
lib.raster.argtypes = [ct.c_int] * 3 + [ct.c_void_p] * 5
lib.project.argtypes = [ct.c_int] * 2 + [ct.c_void_p] * 5
lib.raster.restype = lib.project.restype = None


def cam(a, e):
    a, e = np.deg2rad([a, e])
    forward = np.array([np.cos(a) * np.cos(e), np.sin(a) * np.cos(e), np.sin(e)])
    right = np.cross([0, 0, 1], forward)
    right = right / np.linalg.norm(right)
    down = np.cross(right, forward)
    return np.ascontiguousarray([right, down, forward], dtype=np.float32)


cams = [
    cam(a, e)
    for a, e in [(-90, 0), (0, 0), (90, 0), (180, 0), (90, 89.99), (90, -89.99)]
]


def f32(a):
    return np.ascontiguousarray(a, dtype=np.float32)


def addr(*xs):
    return [x.ctypes.data if x is not None else None for x in xs]


class Mesh:
    def __init__(self, path):
        self.path = path
        self.doc, arr = load(path)
        if (
            len(self.doc["nodes"]) != 1
            or self.doc["nodes"][0].get("mesh") != 0
            or set(self.doc["nodes"][0]) - {"mesh", "name"}
        ):
            raise ValueError("Expected a single static bridge mesh")
        prim = self.doc["meshes"][0]["primitives"][0]
        self.faces = np.ascontiguousarray(
            arr(prim["indices"]).reshape((-1, 3)), dtype=np.int32
        )
        p, n, self.uv = [
            arr(prim["attributes"][k]) for k in ("POSITION", "NORMAL", "TEXCOORD_0")
        ]
        if (
            p.ndim != 2
            or p.shape[1] != 3
            or p.shape != n.shape
            or self.uv.shape != (len(p), 2)
            or not len(self.faces)
            or self.faces.min() < 0
            or self.faces.max() >= len(p)
            or not all(np.isfinite(x).all() for x in (p, n, self.uv))
            or np.abs(p).max() == 0
            or np.abs(self.uv).max() > 2
            or np.abs(n).max() > 2
        ):
            raise ValueError("Invalid bridge mesh attributes")
        R = f32([[1, 0, 0], [0, 0, 1], [0, -1, 0]])
        self.p = f32((p * (0.5 / np.max(np.abs(p)))) @ R)
        self.attr = f32(np.hstack([self.p, n @ R]))

    def raster(self, m, side, attr=True):
        if m is not None:
            screen = f32(self.p @ m.T)
            screen[:, :2] = screen[:, :2] * (side / 1.1) + (side - 1) * 0.5
        else:
            screen = f32(np.c_[self.uv * side - 0.5, np.zeros(len(self.uv))])
        z = np.full((side, side), -99, dtype=np.float32)
        out = np.zeros((side, side, 6), dtype=np.float32) if attr else None
        lib.raster(
            side,
            len(self.p),
            len(self.faces),
            *addr(self.faces, screen, self.attr, z, out),
        )
        return z, out

    def controls(self, side):
        maps = []
        for m in cams:
            z, a = self.raster(m, side)
            a[..., 3:] *= 0.5
            a += 0.5
            maps.append(a.clip(0, 1))
        return np.stack(maps)

    def _legacy_blend(self, uv, images, seam_correction):
        accum = np.zeros((len(uv), 4), np.float32)
        samples = np.empty((len(uv), len(cams), 4), np.float32) if seam_correction else None
        for index, (m, im) in enumerate(zip(cams, images, strict=True)):
            view = np.ascontiguousarray(im.convert("RGB"), dtype=np.uint8)
            depth, _ = self.raster(m, len(view), False)
            contribution = np.zeros_like(accum) if seam_correction else accum
            lib.project(len(view), len(uv), *addr(uv, m, depth, view, contribution))
            if seam_correction:
                samples[:, index] = contribution
                accum += contribution
        del contribution
        known = accum[:, 3] > 1e-9
        coverage = float(known.mean())
        if coverage <= 0.20 or known.sum() < 6:
            raise ValueError("Insufficient UV visibility")
        colors = (accum[:, :3] / np.maximum(accum[:, 3:4], 1e-9)).clip(0, 255)
        if not known.all():
            positions = uv[:, :3]
            good_i = np.flatnonzero(known)
            bad_i = np.flatnonzero(~known)
            search = cKDTree(positions[good_i], balanced_tree=False)
            for start in range(0, len(bad_i), 40000):
                ids = bad_i[start : start + 40000]
                dist, ii = search.query(
                    positions[ids],
                    k=6,
                    workers=min(6, int(os.environ.get("OMP_NUM_THREADS", "1"))),
                )
                w = 1 / (0.0001 + dist) ** 2
                colors[ids] = np.einsum("ij,ijk->ik", w, colors[good_i[ii]]) / w.sum(
                    1, keepdims=True
                )
            del search, good_i, bad_i
        del accum, known
        return colors, coverage, samples

    def bake(self, images, path, atlas=2048, *, seam_correction=True, blend="front"):
        z, attr = self.raster(None, atlas)
        mask = z > -3
        uv = f32(attr[mask])
        del attr, z
        if not len(uv):
            raise ValueError("UV map is empty")
        if blend == "front":
            from mv_front import merge
            colors, coverage, samples = merge(self, uv, cams, images)
            projection, fill = "cpu-front-v1", "position-normal-4nn"
        elif blend == "legacy":
            colors, coverage, samples = self._legacy_blend(uv, images, seam_correction)
            projection, fill = "cpu-depth-angle", "nearest-3d"
        else:
            raise ValueError("Invalid MV-Adapter blend")
        extra = 0.0
        method = None
        if seam_correction:
            from mv_seams import correct, METHOD
            clock = perf_counter()
            colors = correct(self, mask, uv, samples, colors)
            extra = round(perf_counter() - clock, 3)
            method = METHOD
        del samples, uv
        if not np.isfinite(colors).all():
            raise ValueError("Non-finite MV-Adapter color")
        tex = np.zeros((atlas, atlas, 3), np.uint8)
        tex[mask] = np.rint(colors).clip(0, 255).astype(np.uint8)
        distance, index = distance_transform_edt(~mask, return_indices=True)
        pad = (~mask) & (distance <= 10)
        tex[pad] = tex[index[0][pad], index[1][pad]]
        base = path / "albedo.png"
        Image.fromarray(tex).save(base, compress_level=3)
        return {
            "faces": len(self.faces),
            "atlas": atlas,
            "blend": blend,
            "projection": projection,
            "occlusion_fill": fill,
            "seam_correction": seam_correction,
            "seam_method": method,
            "seam_s": extra,
            "visible_uv_fraction": coverage,
            "uv_visibility_warning": coverage < 0.35,
            "base_color_bytes": base.stat().st_size,
        }


# Reference crop follows the upstream MV-Adapter preprocessing (Apache-2.0).
def preprocess_image(image: Image.Image, height, width):
    image = np.array(image)
    alpha = image[..., 3] > 0
    if not alpha.any():
        raise ValueError("Empty front image")
    H, W = alpha.shape
    # get the bounding box of alpha
    y, x = np.where(alpha)
    y0, y1 = max(y.min() - 1, 0), min(y.max() + 1, H)
    x0, x1 = max(x.min() - 1, 0), min(x.max() + 1, W)
    image_center = image[y0:y1, x0:x1]
    # resize the longer side to H * 0.9
    H, W, _ = image_center.shape
    if H > W:
        W = int(W * (height * 0.9) / H)
        H = int(height * 0.9)
    else:
        H = int(H * (width * 0.9) / W)
        W = int(width * 0.9)
    image_center = np.array(
        Image.fromarray(image_center).resize((max(1, W), max(1, H)))
    )
    # pad to H, W
    start_h = (height - H) // 2
    start_w = (width - W) // 2
    image = np.zeros((height, width, 4), dtype=np.uint8)
    image[start_h : start_h + H, start_w : start_w + W] = image_center
    image = image.astype(np.float32) / 255.0
    image = image[:, :, :3] * image[:, :, 3:4] + (1 - image[:, :, 3:4]) * 0.5
    image = (image * 255).clip(0, 255).astype(np.uint8)
    image = Image.fromarray(image)

    return image
