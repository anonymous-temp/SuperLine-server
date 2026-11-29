import json

import pytest
from starlette.testclient import TestClient

from superline import profile
from superline.app import create_app
from superline.config import CONFIG

DEVICE = {"Authorization": "Bearer patient-one"}
OTHER = {"Authorization": "Bearer patient-two"}
OPERATOR = {"Cookie": "sl_op=operator-test-token"}
PATIENT = "P000043"


@pytest.fixture
def s1_home(tmp_path, monkeypatch):
    credentials = tmp_path / "test-credentials"
    credentials.mkdir()
    (credentials / "devices.json").write_text(json.dumps({"patient-one": PATIENT, "patient-two": "P000044"}))
    (credentials / "operator.token").write_text("operator-test-token")
    monkeypatch.setattr(CONFIG, "home", tmp_path)
    monkeypatch.setattr(CONFIG, "secrets_dir", credentials)
    monkeypatch.setattr(CONFIG, "start", "2026-11-18T08:00:00+08:00")
    for patient in (PATIENT, "P000044"):
        profile.put(patient, "simulated_hospital", True, "test")
    return tmp_path


@pytest.fixture
def client(s1_home):
    with TestClient(create_app()) as app:
        yield app


def rpc(client, method, params=None, headers=DEVICE):
    return client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


def call(client, name, args=None, headers=DEVICE):
    response = rpc(client, "tools/call", {"name": name, "arguments": args or {}}, headers)
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    body = result["structuredContent"]
    def without_model_metadata(value):
        if isinstance(value, dict):
            return {key: without_model_metadata(item) for key, item in value.items()
                    if key not in {"estimate", "model"}}
        if isinstance(value, list):
            return [without_model_metadata(item) for item in value]
        return value

    expected = without_model_metadata(body) if name in {"status_read", "forecast", "baseline", "peers_compare", "sched_rollout"} else body
    assert json.loads(result["content"][0]["text"]) == expected
    assert result.get("isError", False) == (not body["ok"])
    assert body["server_time"].endswith("+08:00") and len(body["today"]) == 10
    return body


def confirm(client, ref, kind="proposal", headers=DEVICE):
    return client.post("/app/v1/confirm", headers=headers, json={"kind": kind, "ref": ref, "decision": "confirm"})


def propose(client, req="proposal-001", **item):
    return call(client, "booking_propose", {"request_id": req, "items": [item or {"service": "lab", "date": "2026-11-19", "time": "07:30"}]})["data"]["proposal_id"]
