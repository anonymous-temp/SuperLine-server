import asyncio
import json

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from superline import auth, clock, ledger, wm
from superline.config import CONFIG
from superline import pages

PATIENT = "P000043"
PAD_FACTS = [
    {"id": 2, "patient": PATIENT, "point": "x_pads", "name": "当天用垫片数", "value": 1,
     "observed_at": "2026-11-18", "recorded_at": "2026-11-18T08:00:00+08:00", "source_kind": "checkin",
     "source_text": "今天用一片", "status": "active", "supersedes": None},
    {"id": 1, "patient": PATIENT, "point": "x_pads", "name": "当天用垫片数", "value": 2,
     "observed_at": "2026-11-17", "recorded_at": "2026-11-17T08:00:00+08:00", "source_kind": "checkin",
     "source_text": "今天用两片", "status": "active", "supersedes": None},
]
TIMELINE = [
    {"kind": "booking", "at": "2026-11-20T09:00:00+08:00",
     "data": {"id": "B1", "service": "inject", "dept": "注射室", "date": "2026-11-20", "time": "09:00", "status": "booked"}},
    {"kind": "booking", "at": "2026-11-21T10:00:00+08:00",
     "data": {"id": "B2", "service": "clinic", "dept": "泌尿外科", "date": "2026-11-21", "time": "10:00", "status": "booked"}},
    {"kind": "booking", "at": "2026-11-19T07:30:00+08:00",
     "data": {"id": "B3", "service": "lab", "dept": "检验科", "date": "2026-11-19", "time": "07:30", "status": "booked"}},
    {"kind": "fact", "at": "2026-11-10",
     "data": {"id": 8, "point": "point_629", "observed_at": "2026-11-10", "source_kind": "scale"}},
]
PEERS = {"k": 200, "match_on": ["age"], "peers": [{"patient": "P000044", "similarity": 0.9,
         "weeks_since_surgery": 12, "level_path": [2, 1]}], "position": {"percentile": 75.0, "of_point": "x_pads"}}


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(CONFIG, "secrets_dir", tmp_path)
    clock.init("2026-11-18T08:00:00+08:00")
    monkeypatch.setattr(ledger, "facts", lambda patient, point=None, **kwargs: PAD_FACTS if point == "x_pads" else PAD_FACTS)
    monkeypatch.setattr(ledger, "timeline", lambda patient, **kwargs: TIMELINE)
    monkeypatch.setattr(wm, "peers", lambda req, *, now: PEERS)
    return Starlette(routes=pages.routes())


def token(ttl=3600):
    return auth.mint_page_token(PATIENT, ttl_s=ttl)


@pytest.mark.parametrize("path", ["/m/trajectory", "/m/memory", "/m/foryou"])
def test_pages_require_valid_token_and_set_cookie(app, path):
    with TestClient(app) as client:
        assert client.get(path).status_code == 401
        assert client.get(path, params={"t": token(-1)}).status_code == 401
        response = client.get(path, params={"t": token()})
        assert response.status_code == 200
        assert "sl_page=" in response.headers["set-cookie"]
        assert 'name="viewport"' in response.text
        assert "/static/m/" in response.text
        assert "http://" not in response.text and "https://" not in response.text
        assert client.get(path).status_code == 200
        client.cookies.clear()
        assert client.get(path).status_code == 401


@pytest.mark.parametrize("path", ["/m/api/trajectory", "/m/api/ledger", "/m/api/foryou", "/m/api/forecast"])
def test_read_apis_require_valid_token(app, path):
    with TestClient(app) as client:
        assert client.get(path).status_code == 401
        assert client.get(path, params={"t": token(-1)}).status_code == 401
        if path != "/m/api/forecast":
            response = client.get(path, params={"t": token()})
            assert response.status_code == 200
            assert response.json()["server_time"].endswith("+08:00")
            assert response.json()["today"] == "2026-11-18"


def test_trajectory_data_matches_ledger_and_peers(app):
    with TestClient(app) as client:
        data = client.get("/m/api/trajectory", params={"t": token()}).json()
    assert data["patient"] == PATIENT
    assert data["history"] == sorted(PAD_FACTS, key=lambda row: (row["observed_at"], row["id"]))
    assert data["peers"]["position"] == PEERS["position"]
    assert data["peers"]["estimate"] is True
    assert "75%" in data["peers"]["text"] and "模型参考组" in data["peers"]["text"]
    tasks = {(item["kind"], item["done"]): item for item in data["tasks"]}
    assert tasks["inject", False]["date"] == "2026-11-20"
    assert tasks["clinic", False]["date"] == "2026-11-21"
    assert tasks["lab", False]["date"] == "2026-11-19"
    assert tasks["scale", True]["date"] == "2026-11-10"


def test_ledger_returns_the_same_fact_fields(app):
    with TestClient(app) as client:
        data = client.get("/m/api/ledger", params={"t": token()}).json()
    assert data["facts"] == PAD_FACTS


def test_forecast_is_forwarded_one_batch_at_a_time(app, monkeypatch):
    requests = []

    async def fake_stream(req, *, now):
        requests.append(req)
        yield {"type": "meta", "patient": PATIENT, "weeks": 4, "n": 2, "scenario": req["scenario"],
               "start": {"week": 12, "level": 2, "pads": 2}, "model": {"estimate": True}}
        await asyncio.sleep(0.02)
        yield {"type": "paths", "from": 0, "paths": [[2, 1.8, 1.6, 1.4, 1.2]]}
        await asyncio.sleep(0.02)
        yield {"type": "paths", "from": 1, "paths": [[2, 2, 1.9, 1.8, 1.7]]}
        yield {"type": "summary", "quantiles": {"weeks": [12, 13, 14, 15, 16],
               "p10": [2, 1, 1, 1, 1], "p25": [2, 1.5, 1.4, 1.3, 1.2],
               "p50": [2, 1.8, 1.6, 1.4, 1.2], "p75": [2, 2, 1.8, 1.6, 1.4],
               "p90": [2, 2.2, 2, 1.8, 1.6]}, "goal": {"weeks_to_goal": {"median": 3}}}
        yield {"type": "end"}

    monkeypatch.setattr(wm, "predict_stream", fake_stream)
    with TestClient(app) as client:
        response = client.get("/m/api/forecast", params={"t": token(), "weeks": 4, "n": 2, "scenario": "training"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-ndjson")
    lines = [json.loads(line) for line in response.text.splitlines()]
    assert [line["type"] for line in lines] == ["meta", "paths", "paths", "summary", "end"]
    assert all(line["today"] == "2026-11-18" and line["server_time"].endswith("+08:00") for line in lines)
    assert requests == [{"patient": PATIENT, "weeks": 4, "n": 2, "scenario": {"pfmt_sets_per_day": 3}, "stream": True}]


def test_streaming_response_yields_each_delayed_batch_separately(app, monkeypatch):
    from starlette.requests import Request

    async def fake_stream(req, *, now):
        for kind in ("meta", "paths", "paths", "summary", "end"):
            await asyncio.sleep(0.01)
            yield {"type": kind, "paths": []} if kind == "paths" else {"type": kind}

    monkeypatch.setattr(wm, "predict_stream", fake_stream)
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
             "scheme": "http", "path": "/m/api/forecast", "raw_path": b"/m/api/forecast",
             "query_string": f"t={token()}".encode(), "root_path": "", "headers": [(b"host", b"testserver")],
             "client": ("testclient", 123), "server": ("testserver", 80)}

    async def collect():
        response = await pages.forecast_data(Request(scope))
        assert response.status_code == 200
        return [json.loads(chunk) async for chunk in response.body_iterator]

    chunks = asyncio.run(collect())
    assert [chunk["type"] for chunk in chunks] == ["meta", "paths", "paths", "summary", "end"]
    assert all(set(chunk) >= {"type", "server_time", "today"} for chunk in chunks)


def test_page_structures_and_required_medical_wording(app):
    with TestClient(app) as client:
        trajectory = client.get("/m/trajectory", params={"t": token()}).text
        client.cookies.clear()
        foryou = client.get("/m/foryou", params={"t": token()}).text
    # R25: the page opens on the course map; the forecast band and its legend live in the map's "now" station.
    for text in ("路线图", "模型参考组", "要办的", "最近化验"):
        assert text in trajectory
    assert trajectory.index('id="course"') < trajectory.index('id="recovery-title"')
    assert "照现在这样" in (pages.ASSETS / "course.js").read_text(encoding="utf-8")
    for text in ("新进展", "可能适合你的试验", "与你相关"):
        assert text in foryou
    assert "SuperLine 挑来的新消息" not in foryou
    assert "这不是治疗建议" not in foryou and "给你看看" not in foryou
