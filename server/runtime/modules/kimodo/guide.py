"""Sparse SOMA poses and read-only review metrics for the local Kimodo worker."""

FPS = 30
FRAME_FIELDS = ("reference_frame", "prepare", "recover")


def guide_plan(params, seconds, source):
    """Validate native frame numbers and plan unique frames on the output clock."""
    count, hz = source["frames"], source["fps"]
    if type(count) is not int or not 1 <= count <= 9000 or type(hz) not in (float, int) or not 1 <= hz <= 240:
        raise ValueError("Invalid reference length or frame rate")
    n = round(seconds * FPS)
    for key in FRAME_FIELDS:
        v = params.get(key, -1)
        if type(v) is not int or not -1 <= v < count:
            raise ValueError(f"{key} must be a zero-based frame in the reference")
    f, prep, rec = (params.get(k, -1) for k in FRAME_FIELDS)
    at = params.get("at", -1)
    if type(at) not in (int, float) or not (at == -1 or 0 <= at < seconds):
        raise ValueError("at must be a time inside the requested clip")
    if (f == -1) != (at == -1) or (f == -1 and (prep >= 0 or rec >= 0)):
        raise ValueError("Use reference_frame and at together before setting prepare or recover")
    keys = []

    def add(role, src, dst):
        keys.append(dict(role=role, source_frame=src, frame=dst))

    if f == -1:
        if count < 3:
            raise ValueError("Clip guidance needs at least three source frames")
        add("start", 0, 0)
        add("middle", count // 2, n // 2)
        add("end", count - 1, n - 1)
        return dict(mode="clip", source=source, keys=keys)

    target = round(at * FPS)
    if target >= n:
        raise ValueError("at rounds past the final frame")
    add("target", f, target)
    # Keep 0.067 and 0.2 seconds of context when both clocks permit it.
    for direction, role, pose in ((-1, "prepare", prep), (1, "recover", rec)):
        room = target if direction < 0 else n - 1 - target
        prior = f
        for offset in (2, 6):
            i = f + direction * round(offset * hz / FPS)
            # Do not step back past a nearby explicit stance on this side.
            if pose >= 0 and 0 <= direction * (pose - f) < direction * (i - f):
                continue
            if offset <= room and 0 <= i < count and i != prior:
                add("context", i, target + direction * offset)
                prior = i
        if pose >= 0:
            if room < 9:
                raise ValueError(f"Leave 9 output frames for {role}")
            # Two holds for long lead-ins. Short clips use the available edge.
            for offset in ([24, min(39, room)] if room >= 30 else [min(24, room)]):
                add(role, pose, target + direction * offset)
    return dict(mode="pose", source=source, keys=sorted(keys, key=lambda k: k["frame"]), at=at)


def prepare_reference(job, params, seconds):
    from advanced import previous, copy_checked
    rid = params.get("reference", "")
    if rid == "":
        if any(params.get(k, -1) != -1 for k in (*FRAME_FIELDS, "at")):
            raise ValueError("Select a reference job before setting poses")
        return None
    receipt = previous(rid, ["kimodo", "gemx", "transition"])
    info = receipt["info"]
    source = dict(id=rid, task=receipt["task"], frames=info["frames"], fps=info["fps"])
    plan = guide_plan(params, seconds, source)
    source["sha256"] = copy_checked(receipt, "motion.npz", job / "reference.npz")
    return plan


def constraints(job, plan, model):
    from kimodo.constraints import FullBodyConstraintSet
    import transition as tr
    from modules.kimodo.infer import digest
    path = job / "reference.npz"
    if digest(path) != plan["source"]["sha256"]:
        raise ValueError("Reference changed after verification")
    r, p = tr.native_clip(path, plan["source"])
    ids = [k["source_frame"] for k in plan["keys"]]
    targets = [k["frame"] for k in plan["keys"]]
    r, p = r[ids], p[ids]
    key = FullBodyConstraintSet.from_dict(model.skeleton, dict(
        frame_indices=targets, local_joints_rot=tr.rv(r).tolist(), root_positions=p.tolist()))
    xyz = tr.SK.fk(tr.tt(r), tr.tt(p))[1].numpy()
    return {"constraint_lst": [key]}, xyz


def ground_metrics(xyz, names):
    """Track anatomical landmarks independently from the generated contact labels."""
    import numpy as np
    toes = xyz[:, [names.index(s + "ToeEnd") for s in ("Left", "Right")]]
    ankles = xyz[:, [names.index(s + "Foot") for s in ("Left", "Right")]]
    low = (toes[:, :, 1] <= .025) & (ankles[:, :, 1] <= .095)
    # Only use the middle pair in each run of four consecutive low frames.
    middle = low[:-3] & low[1:-2] & low[2:-1] & low[3:]
    speed = np.linalg.norm(np.diff(toes[:, :, [0, 2]], axis=0), axis=-1)[1:-1] * (100 * FPS)
    planted = np.zeros_like(low)
    for k in range(4):
        planted[k:k + len(middle)] |= middle
    return dict(stable_pairs=int(middle.sum()),
                mean_toe_speed_cm_s=float(speed[middle].mean()) if middle.any() else None,
                below_floor_mm=float(max(0., -toes[:, :, 1].min()) * 1000)), planted.tolist()


def pose_metrics(xyz, names, plan, ref_xyz):
    """Compare wrists and ankles in the pelvis frame. Group separated matches."""
    import numpy as np
    body = [names.index(k) for k in ("Hips", "Chest", "Head", "LeftArm", "RightArm",
            "LeftForeArm", "RightForeArm", "LeftHand", "RightHand", "LeftLeg", "RightLeg",
            "LeftShin", "RightShin", "LeftFoot", "RightFoot")]
    keys = plan["keys"]
    errors = np.linalg.norm(xyz[[k["frame"] for k in keys]][:, body] - ref_xyz[:, body], axis=-1)
    result = dict(key_mean_error_cm=(100 * errors.mean(axis=1)).tolist())
    if plan["mode"] != "pose":
        return result
    index = next(i for i, key in enumerate(keys) if key["role"] == "target")
    t = keys[index]["frame"]
    limbs = [names.index(side + end) for side in ("Left", "Right") for end in ("Hand", "Foot")]
    def offsets(x):
        relative = x[:, limbs] - x[:, names.index("Hips"), None, :]
        across = x[:, names.index("RightLeg")] - x[:, names.index("LeftLeg")]
        xz = across[:, [0, 2]]
        length = np.linalg.norm(xz, axis=1)
        dx, dz = (xz / np.maximum(length[:, None], 1e-6)).T
        a, b = relative[:, :, 0].copy(), relative[:, :, 2].copy()
        relative[:, :, 0] = a * dx[:, None] + b * dz[:, None]
        relative[:, :, 2] = b * dx[:, None] - a * dz[:, None]
        return relative, length > .01
    actual, valid = offsets(xyz)
    expected, ref_valid = offsets(ref_xyz)
    distance = np.linalg.norm(actual - expected[index], axis=-1).max(axis=-1)
    checked = bool(ref_valid[index] and valid[t] and distance[t] <= .10)
    result.update(target_frame=t, target_mean_error_cm=result["key_mean_error_cm"][index],
                  similar_method="pelvis-yaw-v2", similar_checked=checked, similar_frames=[])
    if not checked:
        return result
    # Require two consecutive frames away, then a distinct return at least
    # 0.2 seconds from the requested pose. Ignore a one-frame tracking spike.
    matches = []
    for direction in (-1, 1):
        separated = False
        away = 0
        candidate = None
        for i in range(t + direction, len(xyz) if direction > 0 else -1, direction):
            away = away + 1 if valid[i] and distance[i] >= .18 else 0
            if away == 2:
                if candidate is not None and abs(candidate - t) >= 6:
                    matches.append(candidate)
                candidate, separated = None, True
            elif separated and valid[i] and distance[i] <= .10 and (candidate is None or distance[i] < distance[candidate]):
                candidate = i
        if candidate is not None and abs(candidate - t) >= 6:
            matches.append(candidate)
    result["similar_frames"] = sorted(matches)
    return result
