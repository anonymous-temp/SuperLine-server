"""P0: every fixture validates against its schema; the tool catalogue follows docs/contracts/04-tools.md."""
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

ROOT = Path(__file__).resolve().parent.parent
SCHEMAS = ROOT / "contracts" / "schemas"
FIXTURES = ROOT / "contracts" / "fixtures"


def _registry():
    reg = Registry()
    for p in SCHEMAS.glob("*.schema.json"):
        s = json.loads(p.read_text(encoding="utf-8"))
        reg = reg.with_resource(s["$id"], Resource.from_contents(s))
    return reg


REG = _registry()


def validator(name):
    s = json.loads((SCHEMAS / f"{name}.schema.json").read_text(encoding="utf-8"))
    return Draft202012Validator(s, registry=REG)


@pytest.mark.parametrize("fixture", sorted(p.stem for p in FIXTURES.glob("*.json") if (SCHEMAS / f"{p.stem}.schema.json").exists()))
def test_fixture_matches_schema(fixture):
    v = validator(fixture)
    items = json.loads((FIXTURES / f"{fixture}.json").read_text(encoding="utf-8"))
    for i, item in enumerate(items):
        errs = sorted(v.iter_errors(item), key=lambda e: e.path)
        assert not errs, f"{fixture}[{i}]: {[e.message for e in errs][:3]}"


def test_every_schema_has_fixture():
    for p in SCHEMAS.glob("*.schema.json"):
        assert (FIXTURES / (p.name.replace(".schema.json", ".json"))).exists(), p.name


def test_tool_catalogue_rules():
    cat = json.loads((ROOT / "contracts" / "tools.json").read_text(encoding="utf-8"))
    names = [t["name"] for t in cat["tools"]]
    assert len(names) == len(set(names))
    for t in cat["tools"]:
        assert len(t["name"]) <= 22, t["name"]
        ann, sch = t["annotations"], t["inputSchema"]
        assert sch["type"] == "object"
        assert "patient" not in sch["properties"], f"{t['name']}: tools never take a patient id"
        if not ann["readOnlyHint"]:
            assert "request_id" in sch["required"], f"{t['name']}: writes need request_id"
        if ann.get("x-superline-confirm"):
            assert ann.get("destructiveHint") is True and "confirm_token" in sch["properties"]
            assert "confirm_token" not in sch["required"], "the app injects the token; the model must not be forced to invent one"
    groups = {t["group"] for t in cat["tools"]}
    assert groups == {"ledger", "care", "schedule", "memory", "news", "trials", "knowledge", "clock"}


def test_bootstrap_route_matches_v2_schema(monkeypatch):
    from starlette.testclient import TestClient
    from superline import auth
    from superline.app import create_app

    monkeypatch.setattr(auth, "_devices", lambda: {"m1-test-device": "P000043"})
    client = TestClient(create_app())
    assert client.get("/app/v1/bootstrap").status_code == 401
    reply = client.get("/app/v1/bootstrap", headers={"Authorization": "Bearer m1-test-device"})
    assert reply.status_code == 200
    payload = reply.json()
    validator("bootstrap.v2").validate(payload)
    assert payload["assistant"]["persona_prompt"] == payload["medical_layer"]["persona"]
    # Builds below 104 get no voice block (they crash with it); 104 and later do.
    assert "voice" not in payload
    current = client.get("/app/v1/bootstrap", headers={"Authorization": "Bearer m1-test-device", "X-SuperLine-Build": "104"}).json()
    validator("bootstrap.v2").validate(current)
    assert current["voice"]["realtime_url"].endswith("/inputbase/voice-input/realtime")
