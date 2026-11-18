"""Generate the Line star-map trial assets and serve them on loopback."""

import argparse
import struct
from functools import lru_cache
from pathlib import Path

import numpy as np
import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

HERE = Path(__file__).resolve().parent
TRIAL_URL = "/static/line/space/trial"
PATIENTS = (
    ("干爽", (-109, 9, -4), 40_000),
    ("基本干爽", (-79, 40, -14), 88_000),
    ("轻度漏尿", (-34, 17, 11), 120_000),
    ("中度漏尿", (9, -8, -5), 88_000),
    ("重度漏尿", (43, -31, 1), 40_000),
    ("未评估", (-84, -30, -13), 24_000),
)
DOCTORS = (
    ("泌尿外科", (62, 27, -10), 72_000),
    ("肿瘤内科", (77, 43, -24), 51_000),
    ("放疗科", (95, 32, -8), 36_000),
    ("内分泌科", (112, 43, -27), 30_000),
    ("全科", (80, 13, 2), 39_000),
    ("康复科", (102, 11, -11), 30_000),
    ("检验科", (66, 53, -33), 18_000),
    ("影像科", (119, 23, -21), 24_000),
)
STAR = np.dtype([
    ("pos", "<f4", (3,)),
    ("number", "<u4"),
    ("group", "u1"),
    ("weight", "u1"),
    ("flags", "<u2"),
])
HEADER = struct.Struct("<4I")


def clusters(specs, largest_radius):
    largest = max(count for _, _, count in specs)
    return [
        {
            "key": index,
            "label": label,
            "centre": centre,
            "radius": largest_radius * (count / largest) ** (1 / 3),
            "count": count,
            "colour_index": index,
        }
        for index, (label, centre, count) in enumerate(specs)
    ]


PATIENT_CLUSTERS = clusters(PATIENTS, 19.2)
DOCTOR_CLUSTERS = clusters(DOCTORS, 10.8)
LAYOUT = {
    "server_time": "2026-11-18T08:00:00+08:00",
    "today": "2026-11-18",
    "clusters": PATIENT_CLUSTERS,
    "doctor_clusters": DOCTOR_CLUSTERS,
    "trial_stars": [
        {"trial_id": f"SLT-{index:04d}", "title": f"临床试验 {index:02d}", "pos": pos}
        for index, pos in enumerate((
            (-23, 53, -7), (-8, 39, 3), (5, 52, -20), (15, 35, -7),
            (29, 49, -16), (39, 25, -22), (47, 47, -14), (66, -11, 0),
            (86, -16, -11), (100, -27, -5), (119, -14, -20), (108, -1, -23),
        ), start=1)
    ],
    "frontier_band": {
        "path": [(-109, -56, -25), (-62, -67, -12), (-8, -61, 7),
                 (46, -65, -3), (92, -54, -18), (126, -46, -35)],
        "width": 3.4,
    },
    "beams": [
        {"from": 1, "to": 0, "flow": 132},
        {"from": 2, "to": 1, "flow": 218},
        {"from": 3, "to": 2, "flow": 161},
        {"from": 4, "to": 3, "flow": 66},
    ],
}


def mix(numbers):
    """Avalanche a vector of unsigned 32-bit ids."""
    mixed = (numbers ^ (numbers >> 16)) * np.uint32(0x7FEB352D)
    mixed = (mixed ^ (mixed >> 15)) * np.uint32(0x846CA68B)
    return mixed ^ (mixed >> 16)


def positions(numbers, group):
    uniforms = [(mix(numbers ^ salt) + 0.5) * (2.0 ** -32) for salt in (
        0x842F37A9, 0x91A028CB, 0xC49AA827, 0xB40FE16D,
    )]
    first, second, third, fourth = uniforms
    radial = np.sqrt(-2 * np.log(first))
    angle = 2 * np.pi * second
    offsets = np.column_stack((
        radial * np.cos(angle),
        radial * np.sin(angle),
        np.sqrt(-2 * np.log(third)) * np.cos(2 * np.pi * fourth),
    ))
    # Keep the Gaussian core and smoothly compress its far tail into the pick boundary.
    length = np.linalg.norm(offsets, axis=1)
    scale = np.tanh(length / 2.7) / np.maximum(length, 1e-12)
    return np.asarray(group["centre"]) + offsets * (group["radius"] * scale[:, None])


def records(group, first_id, weight, include_example=False):
    starts = np.arange(first_id, first_id + group["count"], weight, dtype=np.uint32)
    numbers = starts + (mix(starts) % weight) if weight > 1 else starts
    if include_example:
        numbers[(43 - first_id) // weight] = 43
    stars = np.zeros(len(numbers), dtype=STAR)
    stars["pos"] = positions(numbers, group)
    stars["number"] = numbers
    stars["group"] = group["key"]
    stars["weight"] = weight
    return stars


def pack_stars(groups):
    return HEADER.pack(0x534C5354, 1, sum(len(group) for group in groups), STAR.itemsize) + b"".join(
        group.tobytes() for group in groups
    )


@lru_cache(maxsize=2)
def overview(doctors):
    groups = []
    first_id = 1
    for group in DOCTOR_CLUSTERS if doctors else PATIENT_CLUSTERS:
        groups.append(records(group, first_id, 10 if doctors else 5, not doctors and first_id == 1))
        first_id += group["count"]
    return pack_stars(groups)


@lru_cache(maxsize=2)
def cluster(group):
    first_id = 1 + sum(item["count"] for item in PATIENT_CLUSTERS[:group])
    return pack_stars([records(PATIENT_CLUSTERS[group], first_id, 1)])


def binary(request):
    filename = request.path_params["filename"]
    if filename == "overview":
        data = overview(False)
    elif filename == "doctors":
        data = overview(True)
    elif filename in {f"cluster-{index}" for index in range(len(PATIENT_CLUSTERS))}:
        data = cluster(int(filename.removeprefix("cluster-")))
    else:
        return Response(status_code=404)
    return Response(data, media_type="application/octet-stream", headers={"Cache-Control": "max-age=3600"})


app = Starlette(routes=[
    Route("/", lambda request: RedirectResponse(f"{TRIAL_URL}/")),
    Route(f"{TRIAL_URL}/data/layout.json", lambda request: JSONResponse(LAYOUT)),
    Route(f"{TRIAL_URL}/data/{{filename}}.bin", binary),
    Mount(TRIAL_URL, app=StaticFiles(directory=HERE, html=True)),
    Mount("/static/vendor/three", app=StaticFiles(directory=HERE.parents[2] / "vendor" / "three")),
])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    uvicorn.run(app, host="127.0.0.1", port=args.port)
