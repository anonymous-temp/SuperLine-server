import json
import re
import struct
from collections import Counter

import pytest
from starlette.testclient import TestClient

from web.line.space.trial.mock import app

BASE = "/static/line/space/trial/"
HEADER = struct.Struct("<4I")
STAR = struct.Struct("<fffIBBH")
PATIENT_COUNTS = [40_000, 88_000, 120_000, 88_000, 40_000, 24_000]


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as client:
        yield client


def read_stars(client, filename, count):
    response = client.get(BASE + "data/" + filename)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    assert HEADER.unpack_from(response.content) == (0x534C5354, 1, count, 20)
    assert len(response.content) == 16 + count * 20
    return STAR.iter_unpack(response.content[16:])


def test_trial_standalone_serves_local_modules(client):
    response = client.get("/", follow_redirects=True)
    assert response.status_code == 200
    assert response.url.path == BASE
    assert '<html lang="zh-CN">' in response.text
    import_map = re.search(r'<script type="importmap">(.+?)</script>', response.text, re.S)
    libraries = json.loads(import_map.group(1))["imports"]
    assert libraries == {"three": "/static/vendor/three/three.module.min.js"}
    for path in (
        *libraries.values(),
        "/static/vendor/three/three.core.min.js",
        "/static/vendor/three/OrbitControls.js",
        BASE + "main.js",
        BASE + "scene.js",
        BASE + "interaction.js",
        BASE + "data.js",
    ):
        asset = client.get(path)
        assert asset.status_code == 200, path
        assert "javascript" in asset.headers["content-type"], path


def test_trial_layout_groups_beams_trials_and_frontier(client):
    response = client.get(BASE + "data/layout.json")
    assert response.status_code == 200
    layout = response.json()
    assert [group["key"] for group in layout["clusters"]] == list(range(6))
    assert [group["label"] for group in layout["clusters"]] == [
        "干爽", "基本干爽", "轻度漏尿", "中度漏尿", "重度漏尿", "未评估",
    ]
    assert [group["count"] for group in layout["clusters"]] == PATIENT_COUNTS
    assert len(layout["doctor_clusters"]) == 8
    assert sum(group["count"] for group in layout["doctor_clusters"]) == 300_000
    assert {tuple(sorted((beam["from"], beam["to"]))) for beam in layout["beams"]} == {
        (0, 1), (1, 2), (2, 3), (3, 4),
    }
    assert len({beam["flow"] for beam in layout["beams"]}) == 4
    assert all(beam["flow"] > 0 for beam in layout["beams"])
    assert [trial["trial_id"] for trial in layout["trial_stars"]] == [
        f"SLT-{number:04d}" for number in range(1, 13)
    ]
    assert len({tuple(trial["pos"]) for trial in layout["trial_stars"]}) == 12
    assert len(layout["frontier_band"]["path"]) >= 4


def test_trial_full_scale_binaries_and_stable_positions(client):
    layout = client.get(BASE + "data/layout.json").json()
    overview = list(read_stars(client, "overview.bin", 80_000))
    assert Counter(row[4] for row in overview) == {
        group: count // 5 for group, count in enumerate(PATIENT_COUNTS)
    }
    representatives = {row[3]: row for row in overview}
    assert len(representatives) == 80_000
    assert 43 in representatives
    assert all(row[5] == 5 for row in overview)

    first_id = 1
    for group, count in enumerate(PATIENT_COUNTS):
        centre = layout["clusters"][group]["centre"]
        radius_squared = layout["clusters"][group]["radius"] ** 2
        for expected_id, row in enumerate(
            read_stars(client, f"cluster-{group}.bin", count), start=first_id
        ):
            x, y, z, patient_id, actual_group, weight, flags = row
            assert (patient_id, actual_group, weight) == (expected_id, group, 1)
            assert sum((value - axis) ** 2 for value, axis in zip((x, y, z), centre)) <= radius_squared
            if patient_id in representatives:
                sampled = representatives[patient_id]
                assert (*row[:5], flags) == (*sampled[:5], sampled[6])
        first_id += count
    assert first_id == 400_001
    assert client.get(BASE + "data/cluster-6.bin").status_code == 404

    doctors = list(read_stars(client, "doctors.bin", 30_000))
    assert len({row[3] for row in doctors}) == 30_000
    assert all(1 <= row[3] <= 300_000 and row[5] == 10 for row in doctors)
    assert Counter(row[4] for row in doctors) == {
        group["key"]: group["count"] // 10 for group in layout["doctor_clusters"]
    }
