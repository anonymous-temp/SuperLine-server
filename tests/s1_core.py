import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from superline import bus, clock, db, ids, ledger, points, population
from superline.app import create_app
from superline.tools import register
from tests.s1_support import DEVICE, OPERATOR, OTHER, PATIENT, call, client, confirm, propose, rpc, s1_home

ROOT = Path(__file__).resolve().parents[1]


def test_catalogue_transport_and_extension_registration(client, monkeypatch):
    import superline.tools as tools

    for version in ("2025-03-26", "2025-06-18"):
        assert rpc(client, "initialize", {"protocolVersion": version}).json()["result"]["protocolVersion"] == version
    notification = client.post("/mcp", headers=DEVICE, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert notification.status_code == 202 and not notification.content
    assert client.get("/mcp").status_code == 405
    assert rpc(client, "ping", headers={}).status_code == 401
    assert rpc(client, "ping").json()["result"] == {}
    expected = json.loads((ROOT / "contracts/tools.json").read_text())["tools"]
    assert rpc(client, "tools/list").json()["result"]["tools"] == expected
    assert set(tools.HANDLERS) == {tool["name"] for tool in expected}
    assert "about" in call(client, "mem_open")["data"]

    def handler(patient, args):
        return {"data": {"patient": patient, "count": 7}}

    monkeypatch.setattr(tools, "HANDLERS", dict(tools.HANDLERS))
    register("mem_open", handler)
    result = call(client, "mem_open", {"reason": "打开会话", "patient": "P999999"})
    assert result["data"] == {"patient": PATIENT, "count": 7}
    assert result["as_of"] == result["server_time"]
    assert "patient" in result["warnings"][0]
    assert db.connect().execute("SELECT reason FROM tool_calls WHERE tool='mem_open' ORDER BY id DESC").fetchone()[0] == "打开会话"


def test_ledger_write_guards_correction_and_events(client, monkeypatch):
    emitted = []
    monkeypatch.setattr(population, "apply_external", emitted.append)
    request = {"pads": 2, "pfmt_sets": 3, "request_id": "checkin-001"}
    first = call(client, "checkin", request)
    again = call(client, "checkin", request)
    mismatch = call(client, "checkin", {**request, "pads": 8})
    natural = call(client, "checkin", {**request, "request_id": "checkin-002"})
    assert first["data"]["recorded"] == again["data"]["recorded"] and again["duplicate"] is True
    assert mismatch["error"]["code"] == "invalid_argument"
    assert natural["data"]["status"] == "already_recorded"
    assert len(ledger.facts(PATIENT, "x_pads", since="2026-11-18")) == 1
    assert call(client, "checkin", {**request, "observed_at": "2026-11-19", "request_id": "checkin-003"})["error"]["code"] == "future_observation"
    bad = call(client, "scale_submit", {"scale": "ICIQ", "answers": {"point_629": "不存在"}, "request_id": "bad-scale-01"})
    assert bad["error"]["code"] == "invalid_value" and bad["error"]["allowed"] == list(points.ALL["point_629"].options)
    fact = ledger.latest(PATIENT, "x_pads")
    corrected = call(client, "ledger_correct", {"fact_id": fact["id"], "value": 1, "reason": "数错了", "request_id": "correct-001"})
    assert corrected["data"]["fact"]["supersedes"] == fact["id"]
    assert ledger.facts(PATIENT, "x_pads", status="superseded")[0]["id"] == fact["id"]
    assert call(client, "checkin", {**request, "request_id": "checkin-004"})["data"]["status"] == "already_recorded"
    assert all(e["source"] == "app" and e["actor"]["id"] == PATIENT for e in emitted)
    assert {e["kind"] for e in bus.recent(10)} >= {"patient.checkin", "system.forecast"}


def test_seed_and_restart(s1_home, wall_clock):
    with TestClient(create_app()) as client:
        base_count = db.connect().execute("SELECT count(*) FROM facts WHERE source_kind='seed'").fetchone()[0]
        cohort = json.loads((ROOT / "data/seed/cohort.json").read_text())["patients"]
        assert base_count == sum(len(row["facts"]) for row in cohort)
        assert db.connect().execute("SELECT count(*) FROM facts WHERE patient=? AND source_kind='seed'", (PATIENT,)).fetchone()[0] == len(cohort[42]["facts"])
        live = call(client, "checkin", {"pads": 1, "request_id": "restart-facts"})
        ref = propose(client)
        token = confirm(client, ref).json()["confirm_token"]
        booked = call(client, "booking_submit", {"proposal_id": ref, "confirm_token": token, "request_id": "restart-book"})
        assert booked["ok"]
        assert call(client, "reminder_set", {"at": "2026-11-19T09:00:00+08:00", "text": "准备复诊", "request_id": "restart-reminder"})["ok"]
        assert client.post("/api/v1/clock", headers=OPERATOR, json={"advance_days": 2, "rate": 30}).status_code == 202
    wall_clock.set("2026-11-20T09:00:00+08:00")
    with TestClient(create_app()) as client:
        assert client.get("/app/v1/today", headers=DEVICE).json()["today"] == "2026-11-20"
        assert client.get("/api/v1/health", headers=OPERATOR).json()["rate"] == 30
        assert db.connect().execute("SELECT count(*) FROM facts WHERE source_kind='seed'").fetchone()[0] == base_count
        assert ledger.latest(PATIENT, "x_pads")["id"] in live["data"]["recorded"]
        assert client.get(f"/app/v1/proposals/{ref}", headers=DEVICE).json()["status"] == "submitted"
        data = client.get("/app/v1/inbox?wait=0", headers=DEVICE).json()
        assert {"reminder", "lab_result"} <= {m["kind"] for m in data["messages"]}
        assert any(item["kind"] == "booking" for item in ledger.timeline(PATIENT))
        assert client.get(f"/app/v1/proposals/{ref}", headers=OTHER).status_code == 404


def test_confirmation_failures_and_hospital_gate(client, monkeypatch):
    from superline import profile
    from superline.appapi import confirmations

    login = {"card": "9307 1174", "name": "何宁"}
    profile.put(PATIENT, "hospital_login", login, "test")
    assert client.get("/hospital/mine").status_code == 401
    assert client.post("/hospital/login", data=login, follow_redirects=False).status_code == 303
    ref = propose(client)
    missing = client.post("/hospital/confirm", data={"proposal_id": ref})
    assert missing.status_code == 403 and "回 superline 点同意就约上" in missing.text

    def submit(request_id, token=None, proposal=ref):
        args = {"proposal_id": proposal, "request_id": request_id}
        if token:
            args["confirm_token"] = token
        return call(client, "booking_submit", args)

    assert submit("missing-token")["error"]["code"] == "confirm_required"
    with db.tx() as conn:
        other = confirmations.mint(conn, "P000044", "proposal", ref)
    assert submit("foreign-token", other)["error"]["code"] == "confirm_invalid"
    wrong_ref = confirm(client, "NCT04972669", "trial").json()["confirm_token"]
    assert submit("wrong-reference", wrong_ref)["error"]["code"] == "confirm_invalid"
    with monkeypatch.context() as patch:
        patch.setattr(confirmations, "wall_now", lambda: 1000)
        token = confirm(client, ref).json()["confirm_token"]
        patch.setattr(confirmations, "wall_now", lambda: 1600)
        assert submit("expired-token", token)["error"]["code"] == "confirm_expired"
    valid = confirm(client, ref).json()["confirm_token"]
    assert submit("valid-token", valid)["ok"]
    assert submit("valid-token", valid)["duplicate"]
    assert submit("used-token-1", valid)["error"]["code"] == "confirm_invalid"
    assert db.connect().execute("SELECT count(*) FROM confirm_tokens WHERE token_hash=?", (valid,)).fetchone()[0] == 0


def test_complete_result_and_unavailable_world_model(client, monkeypatch):
    from superline import tools

    monkeypatch.setattr(tools, "HANDLERS", dict(tools.HANDLERS))
    register("news_for_me", lambda patient, args: {"data": {"items": ["汉字" * 200] * 30, "count": 30}})
    result = call(client, "news_for_me")
    assert result["data"] == {"items": ["汉字" * 200] * 30, "count": 30}
    assert "as_of" in result
    assert call(client, "forecast")["data"]["estimate"]
    assert call(client, "status_read")["data"]["state_est"]["estimate"]

    def down(*args, **kwargs):
        raise NotImplementedError
    monkeypatch.setattr(tools.care.wm, "predict", down)
    monkeypatch.setattr(tools.care.wm, "state", down)
    assert call(client, "forecast")["error"]["code"] == "unavailable"
    assert call(client, "status_read")["error"]["code"] == "unavailable"


def test_public_ledger_api_validates_and_replays(client, monkeypatch):
    emitted = []
    monkeypatch.setattr(population, "apply_external", emitted.append)
    before = db.connect().execute("SELECT count(*) FROM facts").fetchone()[0]
    fact = ledger.add_fact(PATIENT, "x_pads", 2, "2026-11-18T07:00:00+08:00", "checkin", request_id="direct-001")
    assert ledger.add_fact(PATIENT, "x_pads", 2, "2026-11-18T07:00:00+08:00", "checkin", request_id="direct-001") == {
        **fact, "duplicate": True,
    }
    with pytest.raises(ledger.RuleError, match="请求编号已用于另一项操作"):
        ledger.add_fact(PATIENT, "unknown", "anything", "2027-01-01", "doc", request_id="direct-001")
    repeat = ledger.add_fact(PATIENT, "x_pads", 8, "2026-11-17T23:10:00Z", "checkin")
    assert repeat["status"] == "already_recorded" and repeat["existing"]["id"] == fact["id"]
    assert db.connect().execute("SELECT count(*) FROM facts").fetchone()[0] == before + 1
    assert len(emitted) == 1 and ledger.latest(PATIENT, "x_pads") == fact
    with pytest.raises(ledger.RuleError) as error:
        ledger.add_fact(PATIENT, "x_pads", 1, "2026-11-18T10:00:00+08:00", "checkin")
    assert error.value.error["code"] == "future_observation"


def test_ledger_lab_mapped_points_and_correction(client):
    glucose = ledger.add_fact(PATIENT, "x_glucose", 6.45, None, "lab", source_ref="test-report")
    assert ledger.latest(PATIENT, "point_409")["value"] == 6.45
    result = call(client, "ledger_correct", {"fact_id": glucose["id"], "value": 6.2, "request_id": "correct-lab"})
    assert result["ok"] and ledger.latest(PATIENT, "point_409")["value"] == 6.2
    ledger.add_fact(PATIENT, "x_leak_g", 18, None, "lab", source_ref="test-pad")
    assert ledger.latest(PATIENT, "point_637")["value"] == 18
    assert ledger.latest(PATIENT, "point_638")["value"] == points.ALL["point_638"].options[2]
