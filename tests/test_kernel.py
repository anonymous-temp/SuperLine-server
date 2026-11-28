"""P0 kernel: clock, bus, db, points."""
import asyncio

import pytest
from starlette.testclient import TestClient

from superline import bus, clock, db, ids, points
from superline.app import create_app
from superline.config import CONFIG, Config


def test_clock_rate_and_advance():
    clock.reset_listeners()
    clock.init("2026-11-18T08:00:00+08:00", 1)
    seen = []
    clock.on_advance(lambda old, new: seen.append((old, new)))
    old, new = asyncio.run(clock.advance(days=2))
    assert (new - old).days == 2 and seen and clock.today().isoformat() == "2026-11-20"
    clock.set_rate(300)
    assert clock.rate() == 300
    assert clock.iso().endswith("+08:00")


def test_bus_ids_increase_and_stamp():
    bus.reset()
    got = []
    bus.subscribe(got.append)
    a = bus.publish({"kind": "system.clock", "actor": {"type": "system", "id": "clock"}, "data": {}, "text": "x"})
    b = bus.publish({"kind": "system.clock", "actor": {"type": "system", "id": "clock"}, "data": {}, "text": "y"})
    assert b["id"] == a["id"] + 1 and a["sim_time"].endswith("+08:00") and len(got) == 2


def test_db_schema_and_persistence(tmp_db):
    clock.init("2026-11-18T08:00:00+08:00", 1)
    clock.save(tmp_db)
    bus.save(tmp_db)
    tables = {r[0] for r in tmp_db.execute("select name from sqlite_master where type='table'")}
    assert {"facts", "proposals", "confirm_tokens", "inbox", "cards", "transitions", "meta"} <= tables
    clock.restore(tmp_db, "2030-01-01T00:00:00+08:00")
    assert clock.today().isoformat() == "2026-11-18"


def test_points_and_levels():
    assert len(points.PORTRAIT_KEYS) == 154 and "x_pads" in points.ALL
    assert points.ALL["point_629"].check("从不（0分）") is None
    assert points.ALL["point_629"].check("乱写") == "invalid_value"
    assert points.continence_level(0, 1.0) == 0 and points.continence_level(2, None) == 2
    assert points.continence_level(1, 60) == 4 and points.continence_level(None, None) is None
    assert ids.from_cohort("P043") == "P000043" == "P000043"


@pytest.mark.parametrize("kind", ["memory", "frontier", "matching"])
def test_invalid_integration_mode_fails_config(kind, monkeypatch):
    name = f"SUPERLINE_{kind.upper()}"
    monkeypatch.setenv(name, "unknown")
    with pytest.raises(ValueError, match=name):
        Config()


def test_healthz_reports_selected_integration_modes(monkeypatch):
    monkeypatch.setattr(CONFIG, "memory", "platform")
    from superline import auth

    monkeypatch.setattr(auth, "operator_token", lambda: "test-operator")
    http = TestClient(create_app())
    assert set(http.get("/healthz").json()) == {"ok", "server_time", "today"}
    assert http.get("/api/v1/health").status_code == 401
    assert http.get("/api/v1/health", headers={"Cookie": "sl_op=test-operator"}).json()["integrations"] == {
        "memory": "platform", "frontier": "fake", "matching": "fake",
    }
