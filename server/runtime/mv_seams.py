"""Correct base-colour discontinuities across camera and UV boundaries.

Coordinates are those of mv_geo.Mesh (longest half extent 0.5).
No vertex, UV, normal, metallic or roughness data is written here.
"""
from io import BytesIO
import os
import numpy as np
from PIL import Image
from scipy.sparse import csr_matrix
from scipy.spatial import cKDTree
from glb_budget import _parts

METHOD = "surface-gradient-v1"
ITERATIONS = 110
CHUNK = 100_000


def native_colors(mesh, mask):
    doc = mesh.doc
    pbr = doc["materials"][0]["pbrMetallicRoughness"]
    index = doc["textures"][pbr["baseColorTexture"]["index"]]["source"]
    view = doc["images"][index]["bufferView"]
    with Image.open(BytesIO(_parts(mesh.path, doc)[view])) as im:
        color = im.convert("RGB").resize((mask.shape[1], mask.shape[0]))
        return np.asarray(color)[mask].astype(np.float32)


def edges(surface):
    """Bound query workspace even on a 4K atlas. Reject distant and opposing faces."""
    normal = surface[:, 3:]
    xyz = surface[:, :3].copy()
    tree = cKDTree(xyz, balanced_tree=False)
    n = len(surface)
    k = min(8, n)
    limit = min(6, max(1, int(os.environ.get("OMP_NUM_THREADS", "1"))))
    scale = np.empty(n, np.float32)
    # Use local sample spacing at both ends. Cache the small queries only.
    saved = {}
    def query(start):
        if start in saved:
            return saved.pop(start)
        return tree.query(xyz[start:start + CHUNK], k=k, workers=limit)

    for start in range(0, n, CHUNK):
        d, ix = query(start)
        scale[start:start + len(d)] = np.maximum(1.e-6, d[:, 3:6].mean(1))
        if n <= 1_000_000:
            saved[start] = d, ix
    for start in range(0, n, CHUNK):
        d, ix = query(start)
        i = np.repeat(np.arange(start, start + len(d), dtype=np.int32), k - 1)
        j = ix[:, 1:].ravel().astype(np.int32)
        dist = d[:, 1:].ravel().astype(np.float32)
        cos = np.einsum("ij,ij->i", normal[i], normal[j])
        keep = (dist < np.minimum(.013, 2.45 * np.minimum(scale[i], scale[j]))) & (cos > .58) & (i != j)
        i, j = i[keep], j[keep]
        strength = cos[keep] ** 4 * np.minimum(2.0, (scale[i] / (dist[keep] + 1e-7)) ** 1.35)
        yield i, j, strength


def correct(mesh, mask, surface, samples, colors):
    """Match gradients seen by the same camera on neighbouring surface texels."""
    n = len(surface)
    native = native_colors(mesh, mask)
    # samples contains the rasterizer's per-camera weighted RGB and visibility.
    rgb, reliability = samples[:, :, :3], samples[:, :, 3]
    target = np.empty((n, 3), np.float32)
    for start in range(0, n, CHUNK):
        s = slice(start, start + CHUNK)
        col, weight = rgb[s], reliability[s]
        col /= np.maximum(weight[:, :, None], 1e-15)
        # Avoid grey padding that leaks in along the silhouette.
        gray = ((np.ptp(col, axis=2) < 11) & (np.abs(col[:, :, 1] - 128) < 18)
                & (np.abs(col - native[s, None, :]).mean(2) > 38))
        weight[gray] *= .002
        valid = weight.sum(1) > 1e-9
        v = weight ** .75
        v /= np.maximum(v.sum(1, keepdims=True), 1e-12)
        target[s] = (col * v[:, :, None]).sum(1)
        target[s][~valid] = np.rint(colors[s][~valid])

    rhs = np.zeros((n, 3), np.float32)
    # Store directed edges in CSR row order instead of materializing a dense graph.
    counts = np.zeros(n, np.int32)
    indices, weights = [], []
    for first, second, strength in edges(surface):
        if not len(first):
            continue
        counts[first[0]:first[-1]+1] = np.bincount(first - first[0])
        indices.append(second)
        weights.append(strength)
        for start in range(0, len(first), CHUNK):
            s = slice(start, start + CHUNK)
            i, j = first[s], second[s]
            pair = np.minimum(reliability[i], reliability[j]) ** .74
            total = pair.sum(1, keepdims=True)
            grad = np.einsum("ij,ijk->ik", pair, rgb[i] - rgb[j]) / np.maximum(total, 1e-12)
            # Limit false contrast at grazing angles and on occluded surfaces.
            unseen = total[:, 0] < .00005
            grad[unseen] = np.clip(native[i[unseen]] - native[j[unseen]], -13, 13)
            weak = (np.max(np.abs(grad), 1) > 32) & (total[:, 0] < .009)
            grad[weak] = np.clip(grad[weak], -18, 18)
            diff = (grad - (target[i] - target[j])) * strength[s, None]
            np.add.at(rhs, i, diff)
            np.subtract.at(rhs, j, diff)
    if not weights:
        raise ValueError("No compatible neighbours on the MV-Adapter surface")
    ptr = np.empty(n + 1, np.int32)
    ptr[0] = 0
    np.cumsum(counts, out=ptr[1:])
    graph = csr_matrix((np.concatenate(weights), np.concatenate(indices), ptr), shape=(n, n))
    del indices, weights, native, counts
    graph = graph + graph.T
    anchor = 1.008 * np.asarray(graph.sum(axis=1)) + .0001
    delta = np.zeros_like(target)
    for _ in range(ITERATIONS):
        delta = (graph @ delta + rhs) / anchor
    fixed = (target + np.clip(delta, -48, 48)).clip(0, 255)
    if not np.isfinite(fixed).all():
        raise ValueError("Non-finite MV-Adapter surface correction")
    return fixed
