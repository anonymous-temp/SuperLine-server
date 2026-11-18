"""Deterministic clustered positions and the SLST binary format."""
import json
import struct
from hashlib import blake2s

import numpy as np

from superline import clock, ids, points
from .generate import DEPTS, REGIMENS, STAGES

MODES = {
    "level": tuple(label for _, label in points.LEVELS) + ("未评估",),
    "stage": tuple(f"{stage} 期" for stage in STAGES) + ("未分期",),
    "since_surgery": ("0–3 个月", "3–6 个月", "6–12 个月", "12 个月以上", "无手术日期"),
    "regimen": REGIMENS + ("用药情况未知",),
    "doctors": DEPTS,
}
CENTRES = {
    "level": ((-77, -16, 0), (-45, 18, 8), (-12, -5, -6), (24, 24, 12), (58, 5, -9), (88, -26, 0)),
    "stage": ((-72, 24, 4), (-40, -15, 7), (0, 20, -5), (38, -5, 12), (78, 11, -8)),
    "since_surgery": ((-65, -19, 7), (-36, 16, -7), (-3, -13, 7), (33, 18, -5), (72, -15, 10)),
    "regimen": ((-68, 12, 10), (-29, -12, 0), (7, 18, -5), (45, -17, 12), (83, 8, 0)),
    "doctors": tuple((x, 67 + d % 2 * 16, -33) for d, x in enumerate(range(-84, 85, 24))),
}
STAR = np.dtype([("x", "<f4"), ("y", "<f4"), ("z", "<f4"), ("number", "<u4"),
                 ("group", "u1"), ("weight", "u1"), ("flags", "<u2")])
CLUSTER_LIMIT = 150_000


def groups(arrays, mode, today=None):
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
    return [{"key": i, "label": label, "centre": list(centre), "radius": float(r), "count": int(count),
             "colour_index": i} for i, (label, centre, r, count) in
            enumerate(zip(MODES[mode], CENTRES[mode], radius(state, mode), counts))]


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
                if mode != "doctors" and len(memberships) >= 43 and memberships[42] == code:
                    hashed[np.searchsorted(indices, 42)] = 0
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
    rows = state.conn.execute("SELECT trial_id, result_json FROM trial_runs ORDER BY started_at DESC")
    seen = set()
    for trial_id, result in rows:
        if trial_id in seen:
            continue
        seen.add(trial_id)
        key = int.from_bytes(blake2s(trial_id.encode(), digest_size=4).digest())
        phase = key / 2 ** 32 * 2 * np.pi
        metadata = json.loads(result) if result else None
        title = metadata.get("title") if isinstance(metadata, dict) else None
        trials.append({"trial_id": trial_id, "title": title or trial_id,
                       "pos": [float(89 * np.cos(phase)), 41, float(51 * np.sin(phase))]})
    attention = state.beacons(limit=24)
    links = {(row["patient"], state.doctor(state.index(row["patient"]))["id"]) for row in attention}
    return {"mode": mode, "clusters": clusters(state, mode), "doctor_clusters": clusters(state, "doctors"),
            "trial_stars": trials, "frontier_band": {"centre": [0, -60, 0], "radius": 96, "width": 12},
            "beams": [{"from": doctor, "to": patient} for patient, doctor in sorted(links)]}
