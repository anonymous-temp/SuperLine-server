import json
import struct
import subprocess
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from web.line.dev.mock_server import create_app

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def client():
    app = create_app(operator_token="test-operator", page_size=8)
    with TestClient(app) as test_client:
        assert test_client.get("/api/v1/snapshot").status_code == 401
        entry = test_client.get("/line/?k=test-operator&mode=2d", follow_redirects=False)
        assert entry.status_code == 303
        assert entry.headers["location"].endswith("/line/?mode=2d")
        assert "HttpOnly" in entry.headers["set-cookie"]
        yield test_client


def test_page_and_bench_resources_are_served(client):
    files = [
        "style.css", "main.js", "capability.js", "data/api.js", "data/store.js", "data/stream.js",
        "data/binary.js", "data/events.js", "data/population.js", "data/predict.js", "flat/canvas.js",
        "panels.js", "forecast-chart.js", "dev/bench.html", "dev/bench.js",
    ]
    html = client.get("/line/").text
    assert '<html lang="zh-CN">' in html
    for item in ("Line 星图", "一键巡游", "需要过问", "尿控画像", "时间机", "space-mount"):
        assert item in html
    assert 'href="/static/line/style.css"' in html and 'src="/static/line/main.js"' in html
    for path in files:
        response = client.get(f"/static/line/{path}")
        assert response.status_code == 200, path
        assert response.content, path
    assert 'id="fps"' in client.get("/static/line/dev/bench.html").text
    assert "from '../flat/canvas.js'" in client.get("/static/line/dev/bench.js").text


def test_snapshot_after_batch_matches_incremental_contract(client):
    before = client.get("/api/v1/snapshot").json()
    client.app.state.mock_state.advance()
    client.app.state.mock_state.advance()
    with client.stream("GET", f"/api/v1/stream?after={before['seq']}") as response:
        batches = [json.loads(line.removeprefix("data: ")) for line in response.iter_lines() if line.startswith("data: ")]
    after = client.get("/api/v1/snapshot").json()
    assert [batch["seq"] for batch in batches] == [before["seq"] + 1, after["seq"]]
    assert batches[0]["field_counts"]["point_629"] == 1
    assert before["totals"]["memory_added_today"] == 0
    assert after["totals"]["memory_added_today"] == after["totals"]["memory_forgotten_today"] == 1
    result = subprocess.run(
        ["node", "web/line/tests/compare-snapshots.mjs"], cwd=ROOT, text=True, capture_output=True,
        input=json.dumps({"before": before, "batches": batches, "after": after,
                          "portrait": client.get("/api/v1/portrait").json(),
                          "card": client.get("/api/v1/patients/P000043").json()}),
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_stream_replays_and_resets_old_cursor(client):
    client.app.state.mock_state.advance()
    for kwargs in ({"headers": {"Last-Event-ID": "4410"}}, {"params": {"after": 4410}}):
        with client.stream("GET", "/api/v1/stream", **kwargs) as response:
            body = "".join(response.iter_text())
        assert "event: batch" in body
        assert '"seq": 4411' in body
    with client.stream("GET", "/api/v1/stream?after=1") as response:
        assert "event: reset" in response.read().decode()


def read_binary(response):
    assert response.status_code == 200
    magic, version, count, stride = struct.unpack_from("<IIII", response.content)
    assert (magic, version, stride) == (0x534C5354, 1, 20)
    assert len(response.content) == 16 + count * stride
    return [struct.unpack_from("<3fIBBH", response.content, 16 + i * stride) for i in range(count)]


def test_binary_layout_and_person_routes(client):
    overview = read_binary(client.get("/api/v1/stars/overview.bin?mode=level"))
    assert any(star[3] == 43 for star in overview)
    doctors = read_binary(client.get("/api/v1/doctors/overview.bin"))
    assert {star[4] for star in doctors} == set(range(8))
    for mode, expected in (("level", 6), ("stage", 5), ("since_surgery", 5), ("regimen", 5)):
        clusters = client.get(f"/api/v1/layout?mode={mode}").json()["clusters"]
        assert len(clusters) == expected
        full_ids = set()
        for cluster in clusters:
            offset = 0
            while offset is not None:
                response = client.get("/api/v1/stars/cluster.bin", params={"mode": mode, "group": cluster["key"], "offset": offset})
                for star in read_binary(response):
                    assert star[4] == cluster["key"] and star[5] == 1 and star[3] not in full_ids
                    full_ids.add(star[3])
                offset = response.headers.get("X-Next-Offset")
        assert full_ids == {star[3] for star in overview}
    person = client.get("/api/v1/patients/P000043").json()
    assert person["patient"] == "P000043" and person["latest_facts"]
    assert person["trials"]["matches"][0]["verdict"] == "uncertain"
    assert client.get("/api/v1/patients/P000043/orbit").json()["patient"] == "P000043"
    assert client.get("/api/v1/attention").json()["beacons"]


def test_predict_stream_and_clock(client):
    with client.stream("POST", "/wm/v1/predict", json={"patient": "P000043", "weeks": 16, "n": 80, "stream": True}) as response:
        lines = [json.loads(line) for line in response.iter_lines() if line]
    assert [line["type"] for line in lines] == ["meta", "paths", "paths", "summary", "end"]
    assert lines[0]["model"]["estimate"] is True
    assert len(lines[1]["paths"]) == len(lines[2]["paths"]) == 40
    assert lines[1]["paths"][0][0] == lines[0]["start"]["pads"]
    assert len(lines[3]["quantiles"]["p50"]) == 17
    assert all(len(line["paths"][0]) == 17 for line in lines[1:3])
    for days, rate in ((1, 1), (2, 30), (7, 300)):
        snapshot = client.get("/api/v1/snapshot").json()
        clock = client.post("/api/v1/clock", json={"advance_days": days, "rate": rate})
        assert clock.status_code == 200 and clock.json()["rate"] == rate
        stream = client.get(f"/api/v1/stream?after={snapshot['seq']}").text
        batch = next(json.loads(line[6:]) for line in stream.splitlines() if line.startswith("data: "))
        assert batch["events"][0]["kind"] == "system.clock" and batch["rate"] == rate
        assert clock.json()["today"] > snapshot["today"]
