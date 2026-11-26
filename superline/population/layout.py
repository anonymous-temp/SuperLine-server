"""Deterministic clustered positions and the SLST binary format."""
import struct
from hashlib import blake2s

import numpy as np

from superline import clock, ids, points
from superline.integrations.trials_catalogue import star_list
from .generate import DEPTS, REGIMENS, STAGES


def _disease_blocks():
    """Disease-mode clusters: one per (disease, state), plus a disease's unassessed slot when its spec has one."""
    from superline.wm import specs

    blocks, labels = [], []
    for spec in specs.specs():
        start = len(labels)
        for state in spec.states:
            labels.append(f"{spec.raw['short']['zh']} · {state['zh']}")
        unassessed = spec.population.get("cluster_unassessed")
        if unassessed:
            labels.append(f"{spec.raw['short']['zh']} · {unassessed['zh']}")
        blocks.append((spec, start, len(spec.states), bool(unassessed)))
    return blocks, tuple(labels)


BLOCKS, DISEASE_LABELS = _disease_blocks()


def _disease_centres():
    """Each disease's states on its own arc, diseases side by side; positions only, fixed per spec order."""
    centres = []
    span = 210 / len(BLOCKS)
    for b, (spec, start, count, unassessed) in enumerate(BLOCKS):
        slots = count + unassessed
        left = -105 + b * span + 10
        step = (span - 20) / max(1, slots - 1)
        for j in range(slots):
            x = left + j * step
            y = (-14 if j % 2 else 16) + (8 if b % 2 else 0)
            z = (j % 3 - 1) * 9
            if unassessed and j == slots - 1:
                y, z = -30, -12
            centres.append((round(x, 1), y, z))
    return tuple(centres)


MODES = {
    "disease": DISEASE_LABELS,
    "level": tuple(label for _, label in points.LEVELS) + ("未评估",),
    "stage": tuple(f"{stage} 期" for stage in STAGES) + ("未分期",),
    "since_surgery": ("0–3 个月", "3–6 个月", "6–12 个月", "12 个月以上", "无手术日期"),
    "regimen": REGIMENS + ("用药情况未知",),
    "doctors": DEPTS,
}
CENTRES = {
    "disease": _disease_centres(),
    "level": ((-77, -16, 0), (-45, 18, 8), (-12, -5, -6), (24, 24, 12), (58, 5, -9), (88, -26, 0)),
    "stage": ((-72, 24, 4), (-40, -15, 7), (0, 20, -5), (38, -5, 12), (78, 11, -8)),
    "since_surgery": ((-65, -19, 7), (-36, 16, -7), (-3, -13, 7), (33, 18, -5), (72, -15, 10)),
    "regimen": ((-68, 12, 10), (-29, -12, 0), (7, 18, -5), (45, -17, 12), (83, 8, 0)),
    "doctors": tuple((x, 67 + d % 2 * 16, -33) for d, x in enumerate(range(-84, 85, 24))),
}
STAR = np.dtype([("x", "<f4"), ("y", "<f4"), ("z", "<f4"), ("number", "<u4"),
                 ("group", "u1"), ("weight", "u1"), ("flags", "<u2")])
CLUSTER_LIMIT = 150_000


def unassessed_keys(mode):
    if mode == "level":
        return {len(MODES["level"]) - 1}
    if mode == "disease":
        return {start + count for _, start, count, unassessed in BLOCKS if unassessed}
    return set()


def groups(arrays, mode, today=None, index=None):
    """Cluster codes per person; with `index`, the code of that one row."""
    pick = (lambda key: arrays[key]) if index is None else (lambda key: arrays[key][index])
    if mode == "disease":
        disease = pick("disease")
        result = np.zeros(np.shape(disease), dtype=np.int64)
        for code, (spec, start, count, unassessed) in enumerate(BLOCKS):
            state = pick(spec.state_field)
            slot = np.where((state >= 0) & (state < count), state, count if unassessed else 0)
            result = np.where(disease == code, start + slot, result)
        return result if index is None else int(result)
    if index is not None:
        raise ValueError("Only the disease grouping is computed per row.")
    if mode == "doctors":
        return arrays["doctor_dept"]
    if mode == "since_surgery":
        now = today or clock.today().toordinal()
        day = arrays["surgery_day"]
        months = np.maximum(now - day, 0) / 30.4375
        return np.where(day, np.searchsorted([3, 6, 12], months, side="right"), 4)
    codes = arrays[mode]
    return np.where(codes < 0, len(MODES[mode]) - 1, codes)


def baseline_counts(arrays, day):
    return {mode: np.bincount(groups(arrays, mode, day), minlength=len(labels))
            for mode, labels in MODES.items()}


def radius(state, mode):
    return np.maximum(3.0, .24 * np.cbrt(state.layout_counts[mode]))


def clusters(state, mode):
    counts = np.bincount(groups(state.arrays, mode), minlength=len(MODES[mode]))
    unassessed = unassessed_keys(mode)
    result = [{"key": i, "label": label, "centre": list(centre), "radius": float(r), "count": int(count),
               "colour_index": i, "unassessed": i in unassessed} for i, (label, centre, r, count) in
              enumerate(zip(MODES[mode], CENTRES[mode], radius(state, mode), counts))]
    if mode == "disease":
        for spec, start, count, has_unassessed in BLOCKS:
            for j in range(count + has_unassessed):
                row = result[start + j]
                row["disease"] = spec.id
                row["state"] = spec.states[j]["id"] if j < count else None
                row["colour_index"] = j if j < count else 5
    return result


def mix(values):
    x = np.asarray(values, dtype=np.uint32)
    x = (x ^ (x >> 16)) * np.uint32(0x7FEB352D)
    x = (x ^ (x >> 15)) * np.uint32(0x846CA68B)
    return x ^ (x >> 16)


def positions(state, mode, number, group):
    hashed = [(mix(number + salt).astype(np.float64) + .5) / 2 ** 32
              for salt in (0x123A8F18, 0x2D48977F, 0x19B9649C, 0x440BF2A9)]
    magnitude = np.sqrt(-2 * np.log(hashed[0]))
    offset = np.column_stack((magnitude * np.cos(2 * np.pi * hashed[1]),
                              magnitude * np.sin(2 * np.pi * hashed[1]),
                              np.sqrt(-2 * np.log(hashed[2])) * np.cos(2 * np.pi * hashed[3]))) / 3
    norm = np.linalg.norm(offset, axis=1)
    offset /= np.maximum(1, norm[:, None])
    return np.asarray(CENTRES[mode])[group] + offset * radius(state, mode)[group, None]


def binary(state, mode, group, offset=0):
    memberships = groups(state.arrays, mode)
    group_count = len(MODES[mode])
    counts = np.bincount(memberships, minlength=group_count)
    chosen = []
    if group is None:
        limit = min(30_000 if mode == "doctors" else 80_000, len(memberships))
        exact = counts * limit / len(memberships)
        sizes = np.maximum(exact.astype(int), counts > 0)
        while sizes.sum() > limit:
            excess = np.where(sizes > 1, sizes - exact, -np.inf)
            sizes[np.argmax(excess)] -= 1
        if sizes.sum() < limit:
            priority = np.argsort(exact - sizes)[::-1]
            sizes[priority[:limit - sizes.sum()]] += 1
        for code, (count, size) in enumerate(zip(counts, sizes)):
            if size == 0:
                continue
            indices = np.flatnonzero(memberships == code)
            if size < count:
                hashed = mix(indices.astype(np.uint32) + np.uint32(0x5D921C1C))
                if mode != "doctors":
                    # Live patients (with their own ledgers) always appear among the sampled stars.
                    hashed[state.arrays["live"][indices]] = 0
                indices = np.sort(indices[np.argpartition(hashed, size - 1)[:size]])
            base, remainder = divmod(count, size)
            weights = np.full(size, base, dtype=np.uint8)
            weights[:remainder] += 1
            chosen.append((indices, weights))
    else:
        indices = np.flatnonzero(memberships == group)[offset:offset + CLUSTER_LIMIT]
        chosen.append((indices, np.ones(len(indices), dtype=np.uint8)))
    indexes = np.concatenate([part[0] for part in chosen])
    nr = (indexes + 1).astype(np.uint32)
    group_ids = memberships[indexes]
    stars = np.zeros(len(indexes), dtype=STAR)
    if len(indexes):
        loc = positions(state, mode, nr, group_ids)
        stars["x"], stars["y"], stars["z"] = loc.T
        stars["number"], stars["group"] = nr, group_ids
        stars["weight"] = np.concatenate([part[1] for part in chosen])
        if mode != "doctors":
            a = state.arrays
            stars["flags"] = (a["glucose_since"][indexes] | a["overdue_since"][indexes] | a["missed_since"][indexes]) != 0
    return struct.pack("<4I", 0x534C5354, 1, len(indexes), STAR.itemsize) + stars.tobytes()


def layout(state, mode):
    trials = []
    for trial in star_list():
        trial_id = trial["trial_id"]
        key = int.from_bytes(blake2s(trial_id.encode(), digest_size=4).digest())
        phase = key / 2 ** 32 * 2 * np.pi
        trials.append({**trial,
                       "pos": [float(89 * np.cos(phase)), 41, float(51 * np.sin(phase))]})
    live = []
    for patient, row in sorted(state.placed.items()):
        group = overlay_group(row, mode)
        number = np.asarray([ids.patient_num(patient)], dtype=np.uint32)
        pos = positions(state, mode, number, np.asarray([group]))[0]
        live.append({"patient": patient, "group": group, "pos": [round(float(v), 3) for v in pos]})
    attention = state.beacons(limit=24)
    links = {(row["patient"], state.doctor(state.index(row["patient"]))["id"]) for row in attention}
    return {"mode": mode, "clusters": clusters(state, mode), "doctor_clusters": clusters(state, "doctors"),
            "trial_stars": trials, "frontier_band": {"centre": [0, -60, 0], "radius": 96, "width": 12},
            "beams": [{"from": doctor, "to": patient} for patient, doctor in sorted(links)], "live_stars": live}


def overlay_group(row, mode):
    """The cluster of a real patient outside the cohort (only his disease and state are known)."""
    last = len(MODES[mode]) - 1
    if mode == "disease":
        for spec, start, count, unassessed in BLOCKS:
            if spec.id == row.get("disease"):
                state = row.get("dstate") if spec.state_field != "level" else row.get("level")
                return start + state if state is not None and 0 <= state < count else start + (count if unassessed else 0)
    if mode == "level" and row.get("level") is not None:
        return int(row["level"])
    return last


def patient_groups(state, patient):
    """The cluster index of one patient under every grouping, so pages never derive it themselves."""
    index = state.index_or_none(patient)
    if index is None:
        row = state.placed.get(patient, {})
        return {mode: overlay_group(row, mode) for mode in MODES if mode != "doctors"}
    result = {}
    for mode in MODES:
        if mode == "doctors":
            continue
        if mode == "disease":
            result[mode] = groups(state.arrays, mode, index=index)
        else:
            arrays = {key: state.arrays[key][index:index + 1] for key in ("level", "stage", "regimen", "surgery_day")}
            result[mode] = int(groups(arrays, mode)[0])
    return result
