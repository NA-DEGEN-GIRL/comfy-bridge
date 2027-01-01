"""Depth-aware front-priority blend for the six fixed orthographic MV-Adapter cameras."""

import os
import numpy as np
from scipy.ndimage import maximum_filter, minimum_filter, distance_transform_edt
from scipy.spatial import cKDTree

CHUNK = 100_000


def project(surface, camera, view, depth, out):
    # Match the orthographic pixel centres used by Mesh.controls.
    size = len(view)
    if view.shape != (size, size, 3):
        raise ValueError("Expected square RGB views")
    scale = size / 1.1
    # Attenuate silhouettes and internal depth edges,
    # with a nonzero lower bound to keep thin features.
    discontinuity = maximum_filter(depth, 3) - minimum_filter(depth, 3) > 0.014
    conf = np.clip((distance_transform_edt(~discontinuity) + 0.45) / 3.5, 0.12, 1)
    conf = (conf * np.clip(distance_transform_edt(depth > -3) / 2.6, 0, 1)).astype(
        "f"
    ) ** 2
    for start in range(0, len(surface), CHUNK):
        seg = slice(start, start + CHUNK)
        face = surface[seg, 3:] @ camera[2]
        rows = np.flatnonzero(face > 0.09)
        if not len(rows):
            continue
        a = face[rows]
        x, y, target = (surface[seg][rows, :3] @ camera.T).T
        x, y = x * scale + (size - 1) * 0.5, y * scale + (size - 1) * 0.5
        ix, iy = np.floor(x).astype("i"), np.floor(y).astype("i")
        inside = (ix >= 0) & (iy >= 0) & (ix + 1 < size) & (iy + 1 < size)
        fx, fy = x - ix, y - iy
        ix, iy = ix.clip(0, size - 2), iy.clip(0, size - 2)
        limit = np.minimum(0.006, 1.15 / (scale * a))
        weight = np.zeros_like(a)
        rgb = np.zeros((len(a), 3), "f")
        for px, wx in ((ix, 1 - fx), (ix + 1, fx)):
            for py, wy in ((iy, 1 - fy), (iy + 1, fy)):
                valid = inside & (np.abs(depth[py, px] - target) < limit)
                w = (wx * wy * valid * conf[py, px]).astype("f")
                rgb += view[py, px] * w[:, None]
                weight += w
        factor = a**5
        factor[weight < 0.0012] = 0
        out[rows + start, :3] = rgb * factor[:, None]
        out[rows + start, 3] = weight * factor


def vote(samples):
    # Estimate only from horizontal cameras for BOTH poles. Mixing the pole
    # processed first into the reference would make the second order-dependent.
    for start in range(0, len(samples), CHUNK):
        block = samples[start : start + CHUNK]
        # Scale both RGB contributions and their weights so brightness is preserved.
        block[:, 0] *= 2.65
        horizontal = block[:, :4].sum(1)
        prior = horizontal[:, :3] / np.maximum(horizontal[:, 3:4], 1e-12)
        for j in (4, 5):
            pole = block[:, j]
            polar = pole[:, :3] / np.maximum(pole[:, 3:4], 1e-12)
            disagreement = np.abs(prior - polar).mean(1)
            confidence = np.clip(horizontal[:, 3] / 0.060, 0, 1)
            agree = 1 / (1 + (disagreement / 19.0) ** 4)
            pole *= (1 - confidence * (1 - agree))[:, None]


def fill(surface, samples):
    tot = samples.sum(1)
    ok = tot[:, 3] > 1e-8
    if ok.mean() <= 0.20 or ok.sum() < 6:
        raise ValueError("Insufficient UV visibility")
    colors = tot[:, :3] / np.maximum(tot[:, 3:4], 1e-8)
    missing = np.flatnonzero(~ok)
    if len(missing):
        visible = np.flatnonzero(ok)
        coords = surface.copy()
        coords[:, 3:] *= 0.012
        tree = cKDTree(coords[visible], balanced_tree=False)
        for start in range(0, len(missing), CHUNK):
            ids = missing[start : start + CHUNK]
            d, ix = tree.query(
                coords[ids],
                k=4,
                workers=min(3, max(1, int(os.getenv("OMP_NUM_THREADS", 1)))),
            )
            w = 1 / (d * d + 1e-7)
            colors[ids] = np.einsum("ij,ijk->ik", w, colors[visible[ix]]) / w.sum(
                1, keepdims=True
            )
    return colors, float(ok.mean())


def merge(mesh, surface, cameras, images):
    """Return blended RGB, UV coverage and per-camera data for optional seam correction."""
    samples = np.zeros((len(surface), len(cameras), 4), np.float32)
    for i, (camera, image) in enumerate(zip(cameras, images, strict=True)):
        rgb = np.asarray(image.convert("RGB"), np.uint8)
        depth, _ = mesh.raster(camera, len(rgb), False)
        project(surface, camera, rgb, depth, samples[:, i])
    vote(samples)
    colors, coverage = fill(surface, samples)
    return colors, coverage, samples
