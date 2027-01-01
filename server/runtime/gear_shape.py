"""Coarse, unprompted surface partitioning. Requires only NumPy and SciPy.

Topology is computed on position-welded shadow indices. Output always indexes
the *input* triangles, preserving texture seams and all internal geometry.
"""
import time
import numpy as np
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import connected_components, dijkstra, maximum_flow, breadth_first_order
from scipy.spatial import cKDTree


def _dual(f, nv):
    edges = np.concatenate((f[:, [0, 1]], f[:, [1, 2]], f[:, [2, 0]]))
    keys = np.min(edges, axis=1) * np.int64(nv) + np.max(edges, axis=1)
    order = np.argsort(keys, kind='stable')
    k = keys[order]
    equal = k[1:] == k[:-1]
    a, b = order[:-1][equal], order[1:][equal]
    return a % len(f), b % len(f), edges[a]


def _graph(n, a, b, w):
    x = csr_matrix((w, (a, b)), shape=(n, n))
    return x + x.T


def _cut(idx, src, dst, capacity, centers, area, total):
    """Find opposing surface extremes and cut the cheapest cross-section."""
    n = len(idx)
    if n < 40 or area[idx].sum() < total * .104:
        return None
    loc = np.full(len(area), -1, np.int32)
    loc[idx] = np.arange(n)
    a, b = loc[src], loc[dst]
    ok = (a >= 0) & (b >= 0)
    a, b, cap = a[ok], b[ok], capacity[ok]
    c, ar = centers[idx], area[idx]
    mass = ar.sum()
    g = _graph(n, a, b, np.maximum(1.e-9, np.linalg.norm(c[a] - c[b], axis=1)))
    if not len(a):
        return None
    da = dijkstra(g, indices=np.argmax(np.linalg.norm(c-np.average(c,axis=0,weights=ar), axis=1)))
    if not np.all(np.isfinite(da)):
        return None
    db = dijkstra(g, indices=np.argmax(da))
    da = dijkstra(g, indices=np.argmax(db))
    # Along a geodesic diameter, far apart arms also get different values
    # when their tips are very close in Euclidean space.
    scalar = da - db
    span = np.ptp(scalar)
    if span < 1.e-8:
        return None
    scalar = (scalar - scalar.min()) / span
    # Two overlapping windows prevent a single sharp feature at one extremity
    # from monopolizing the result. All thresholding uses surface area.
    order = np.argsort(scalar)
    cum = np.cumsum(ar[order]) / mass
    def quantile(q):
        return scalar[order[min(n-1, np.searchsorted(cum, q))]]
    base = np.clip(np.rint(cap * 1.e6), 1, 10**7).astype(np.int32)
    best = None
    for low, high in [(.16, .84), (.34, .66)]:
        left, right = np.where(scalar <= quantile(low))[0], np.where(scalar >= quantile(high))[0]
        if scalar[left].max() >= scalar[right].min():
            continue
        u = np.r_[a,b,np.full(len(left),n),right]
        v = np.r_[b,a,left,np.full(len(right),n+1)]
        w = np.r_[base,base,np.full(len(left)+len(right),100000000,dtype=np.int32)]
        matrix = csr_matrix((w,(u,v)), shape=(n+2,n+2))
        residual = matrix - maximum_flow(matrix, n, n+1).flow
        residual.eliminate_zeros()
        seen = breadth_first_order(residual,n,directed=True,return_predecessors=False)
        side = np.zeros(n+2, bool)
        side[seen] = True
        side = side[:n]
        sep = side[a] != side[b]
        vol = ar[side].sum()
        smaller = min(vol, mass-vol)
        if smaller < total * .032 or not np.any(sep):
            continue
        score = cap[sep].sum() * np.sqrt(1/vol + 1/(mass-vol)) * (total/mass)**.37
        if best is None or score < best[0]:
            best = float(score), idx[side], idx[~side]
    return best


def segment(v, f, *, limit=.46):
    """Return one 1-based part ID per input triangle and JSON-safe statistics.

    Use vertex positions in a common space and zero-based triangle indices.
    Part IDs follow descending exterior area before inner shells are assigned.
    Open surfaces, inverted shells and narrow decorative joins can confuse the
    volume and neck heuristics. A single part is a valid result.
    """
    start = time.perf_counter()
    xyz, f = np.asarray(v), np.asarray(f)
    if (xyz.ndim != 2 or xyz.shape[1] != 3 or len(xyz) < 3
            or xyz.dtype.kind not in "iuf" or not np.isfinite(xyz).all()):
        raise ValueError("Expected at least three finite XYZ positions")
    if (f.ndim != 2 or f.shape[1] != 3 or not len(f)
            or f.dtype.kind not in "iu" or f.min() < 0 or f.max() >= len(xyz)):
        raise ValueError("Expected zero-based triangle indices within the vertex array")
    limit = float(limit)
    if not np.isfinite(limit) or limit < 0:
        raise ValueError("Expected a finite nonnegative cut limit")
    xyz, f = xyz.astype(np.float64, copy=False), f.astype(np.int64, copy=False)
    try:
        with np.errstate(over="raise", invalid="raise"):
            xyz = (xyz - xyz.mean(axis=0)) / max(np.ptp(xyz, axis=0).max(), 1e-12)
    except FloatingPointError as exc:
        raise ValueError("Vertex coordinates exceed the supported range") from exc
    points, inverse = np.unique(xyz, axis=0, return_inverse=True)
    faces = inverse.reshape(-1)[f]
    tri = points[faces]
    center = tri.mean(axis=1)
    normal = np.cross(tri[:,1]-tri[:,0], tri[:,2]-tri[:,0])
    area = np.linalg.norm(normal, axis=1) / 2
    if not np.any(area > 0):
        raise ValueError("The mesh has no nondegenerate triangles")
    signed = np.einsum('ij,ij->i', normal, center) / 6
    normal /= np.maximum(2*area[:,None], 1e-15)
    a, b, edge = _dual(faces, len(points))
    count, component = connected_components(_graph(len(f), a, b, np.ones(len(a))), directed=False)
    mass = np.bincount(component, weights=area)
    volume = np.bincount(component, weights=signed)
    orient = -1 if volume[np.argmax(np.abs(volume))] < 0 else 1
    inside = volume * orient < -1e-11
    exterior = (~inside) & (mass >= mass.max()*.012)
    if not exterior.any():
        exterior[np.argmax(mass)] = True
    kept = np.argsort(-mass)
    groups = [np.flatnonzero(component == k) for k in kept[exterior[kept]][:10]]
    total = sum(area[x].sum() for x in groups)
    size = np.linalg.norm(points[edge[:,0]]-points[edge[:,1]], axis=1)
    delta = center[b]-center[a]
    bend = -orient * np.einsum('ij,ij->i',normal[b]-normal[a],delta) / np.maximum(np.linalg.norm(delta, axis=1),1e-12)
    weights = size * (.10 + .90/(1 + (np.maximum(bend,0) / .27)**2))
    proposed = {}
    decisions = []
    while len(groups) < 10 and total > 0:
        candidates = []
        for i, idx in enumerate(groups):
            if id(idx) not in proposed:
                proposed[id(idx)] = _cut(idx, a, b, weights, center, area, total)
            cut = proposed[id(idx)]
            if cut is not None:
                candidates.append((cut[0], i))
        if not candidates:
            break
        score, i = min(candidates)
        if score > limit:
            break
        _, one, two = proposed.pop(id(groups[i]))
        groups[i:i+1] = [one,two]
        decisions.append(round(score,4))
    # An inner wall can remain joined to the outside by just a few edges.
    # A cheap neck cut may free it. Re-check oriented volume about each
    # piece's own centroid so these walls also inherit exterior labels.
    surfaces = []
    absorbed = 0
    for idx in groups:
        origin = center[idx].mean(axis=0)
        local_volume = np.sum(area[idx] * np.einsum('ij,ij->i', center[idx]-origin,normal[idx]))
        if local_volume * orient < -1.e-12:
            absorbed += len(idx)
        else:
            surfaces.append(idx)
    if surfaces:
        groups = surfaces
    else:
        absorbed = 0
    labels = np.zeros(len(f), np.int32)
    for i, idx in enumerate(sorted(groups, key=lambda x: -area[x].sum()),1):
        labels[idx] = i
    missing = np.where(labels==0)[0]
    if len(missing):
        exterior_idx = np.flatnonzero(labels)
        d, nn = cKDTree(center[exterior_idx]).query(center[missing], k=min(9,len(exterior_idx)))
        d, nn = d.reshape(len(missing),-1), nn.reshape(len(missing),-1)
        votes = np.zeros((len(missing),len(groups)+1))
        np.add.at(votes, (np.arange(len(missing))[:,None],labels[exterior_idx[nn]]), 1/(d+1.e-5)**2)
        labels[missing] = votes.argmax(axis=1)
    meta = dict(method='surface_neck_cut_v1',cut_limit=limit,groups=len(groups),shells=int(count),
                inner_shells=int(inside.sum()),inner_faces=int(inside[component].sum()),
                inward_patch_faces=absorbed,assigned_from_exterior=len(missing),cut_scores=decisions,
                counts=np.bincount(labels)[1:].tolist(),seconds=round(time.perf_counter()-start,4))
    return labels, meta
