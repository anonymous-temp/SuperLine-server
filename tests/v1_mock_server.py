import json
import struct
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from web.line.dev.mock_server import create_app

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def client():
    app = create_app()
    with TestClient(app) as test_client:
        test_client.app_state = app.state.mock_state
        yield test_client


def test_page_and_bench_resources_are_served(client):
    resources = [
        "/line/",
        "/line/style.css",
        "/line/main.js",
        "/line/data/store.js",
        "/line/data/stream.js",
        "/line/data/binary.js",
        "/line/data/predict.js",
        "/line/flat/canvas.js",
        "/line/panels.js",
        "/line/forecast-chart.js",
        "/line/dev/bench.html",
        "/line/dev/bench.js",
    ]
    for path in resources:
        response = client.get(path)
        assert response.status_code == 200, path
        assert response.content, path


def test_snapshot_after_batch_matches_incremental_contract(client):
    before = client.get("/api/v1/snapshot").json()
    batch = client.app_state.batches[0]
    client.app_state.advance()
    after = client.get("/api/v1/snapshot").json()

    assert before["seq"] + 1 == batch["seq"] == after["seq"]
    assert after["levels"] == batch["levels"]
    assert after["current"] == client.app_state.current
    assert after["totals"] == batch["totals"]
    before_options = {
        item["value"]: item["count"]
        for field in before["portrait"]["distributions"]
        if field["field"] == "point_629"
        for item in field["items"]
    }
    after_options = {
        item["value"]: item["count"]
        for field in after["portrait"]["distributions"]
        if field["field"] == "point_629"
        for item in field["items"]
    }
    for option, delta in batch["counts"]["point_629"].items():
        assert after_options[option] == before_options[option] + delta


def test_stream_replays_and_resets_old_cursor(client):
    with client.stream("GET", "/api/v1/stream", headers={"Last-Event-ID": "4410"}) as response:
        body = "".join(response.iter_text())
    assert "event: batch" in body
    assert '"seq": 4411' in body

    with client.stream("GET", "/api/v1/stream", headers={"Last-Event-ID": "1"}) as response:
        body = "".join(response.iter_text())
    assert "event: reset" in body


def test_binary_layout_and_person_routes(client):
    response = client.get("/api/v1/stars/overview.bin?mode=level")
    assert response.status_code == 200
    magic, version, count, stride = struct.unpack_from("<IIII", response.content)
    assert magic == 0x534C5354
    assert version == 1
    assert stride == 20
    assert len(response.content) == 16 + count * stride
    assert any(struct.unpack_from("<I", response.content, 16 + i * 20 + 12)[0] == 43 for i in range(count))

    doctors = client.get("/api/v1/doctors/overview.bin")
    assert doctors.status_code == 200
    assert len(doctors.content) > 16
    assert client.get("/api/v1/stars/cluster.bin?mode=level&group=2").status_code == 200
    assert len(client.get("/api/v1/layout?mode=level").json()["clusters"]) == 6

    person = client.get("/api/v1/patients/P000043").json()
    assert person["patient"] == "P000043"
    assert person["latest_facts"]
    assert client.get("/api/v1/patients/P000043/orbit").json()["patient"] == "P000043"
    assert client.get("/api/v1/portrait").json()["current"]
    assert client.get("/api/v1/attention").json()["beacons"]


def test_predict_stream_and_clock(client):
    with client.stream("POST", "/wm/v1/predict", json={"patient": "P000043", "weeks": 16, "n": 80, "stream": True}) as response:
        lines = [json.loads(line) for line in response.iter_lines() if line]
    assert [line["type"] for line in lines] == ["meta", "paths", "paths", "summary", "end"]
    assert sum(len(line.get("paths", [])) for line in lines) == 80
    assert lines[0]["model"]["estimate"] is True

    clock = client.post("/api/v1/clock", json={"advance_days": 2, "rate": 300})
    assert clock.status_code == 200
    assert clock.json()["rate"] == 300
    assert clock.json()["today"] == "2026-11-22"
