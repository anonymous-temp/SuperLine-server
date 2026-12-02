"""Cross-package assertions against the assembled application."""
import asyncio
import re
import sqlite3

import numpy as np
import pytest
from starlette.routing import Mount, WebSocketRoute
from starlette.websockets import WebSocketDisconnect

from superline import bus, clock, db, ledger, population
from superline.config import CONFIG
from superline.integrations import base, frontier
from superline.tools import memory
from tests.s1_support import DEVICE, OPERATOR, PATIENT, call, client, propose, s1_home


def test_turn_outage_and_partial_patient_views(client, monkeypatch):
    async def down(*args, **kwargs):
        raise base.Unavailable("offline")
    monkeypatch.setattr(memory, "submit_turn_for", down)
    monkeypatch.setattr(memory, "memory_view", down)
    monkeypatch.setattr(memory, "orbit_view", down)
    response = client.post("/app/v1/turns", headers=DEVICE, json={
        "request_id": "turn-offline", "turn": [{"role": "user", "text": "喜欢散步", "ts": clock.iso()}]})
    assert response.status_code == 202 and response.json()["queued"]
    for suffix in ("", "/orbit"):
        body = client.get(f"/api/v1/patients/{PATIENT}{suffix}", headers=OPERATOR).json()
        assert body["memory"] == [] and body["unavailable"] and body["unavailable_fields"] == ["memory"]
        assert {"trials", "pushes", "drugs", "bookings"} <= body.keys()


def test_held_proposal_blocks_push_until_declined(client):
    ref = propose(client)
    assert frontier.is_busy(PATIENT)
    r = client.post("/app/v1/confirm", headers=DEVICE, json={"kind": "proposal", "ref": ref, "decision": "decline"})
    assert r.is_success and not frontier.is_busy(PATIENT)


def test_roster_and_population_count(client):
    roster = population.detail_patient_ids()
    actual = [row[0] for row in db.connect().execute(
        "SELECT DISTINCT patient FROM facts WHERE source_kind='sim' AND source_ref='population.detail' ORDER BY patient")]
    assert list(roster) == actual and len(actual) == min(CONFIG.detail_n, 50000, CONFIG.pop_n - 100) and PATIENT not in roster
    criteria = {"condition": "prostate_cancer", "on_adt": True, "stage_in": ["III"]}
    from superline.population.generate import STAGES
    arrays = population.get_state().arrays
    expected = np.count_nonzero((arrays["stage"] == STAGES.index("III")) & (arrays["on_adt"] == 1))
    assert population.count_relevant(criteria) == expected > 0
    result = frontier.population_relevance({"title": "高危前列腺癌 ADT", "population_criteria": criteria})
    assert result == {"relevant": expected, "basis": "population"}


def test_access_on_every_mounted_route(client):
    """Exercise every registered method before sending it any patient information."""
    # /app/v1/auth/methods only says which sign-in methods exist (the first-run page asks before it has an account).
    public = {"/healthz", "/", "/legal/privacy", "/legal/terms", "/legal/version", "/app/v1/auth/methods"}
    for route in client.app.routes:
        if isinstance(route, Mount):
            continue  # Asset mounts are exercised by the page integration tests.
        if isinstance(route, WebSocketRoute):
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(route.path):
                    pytest.fail("anonymous socket accepted")
            continue
        else:
            path = re.sub(r"\{[^}]+\}", "1", route.path).replace("/book/1", "/book/lab")
            methods = route.methods - {"HEAD"}
        for method in methods:
            response = client.request(method, path, follow_redirects=False)
            expected = 200 if path in public else 401
            if path in {"/app/v1/version", "/download-qr.svg", "/inputbase/voice-input/health"}:
                expected = 503
            assert response.status_code == expected, (method, path, response.status_code)

    entry = client.get("/line/?k=operator-test-token&mode=2d", follow_redirects=False)
    assert entry.status_code == 302 and entry.headers["location"] == "/static/line/index.html?mode=2d"
    assert "sl_op" in entry.cookies


def test_rebuilding_lifespan_replaces_clock_subscription():
    seen = []
    first = clock.on_advance(lambda *_: seen.append("old"), key="integration-test")
    second = clock.on_advance(lambda *_: seen.append("new"), key="integration-test")
    first()
    try:
        asyncio.run(clock.advance(hours=1))
        assert seen == ["new"]
    finally:
        second()


def test_push_delivery_rolls_back_card_on_failure(client, monkeypatch):
    from tests.c2_frontier_test_support import deepseek_transport

    conn = db.connect()

    def count():
        return conn.execute("SELECT count(*) FROM cards WHERE type='push.news'").fetchone()[0]

    before = count()
    conn.execute("""CREATE TRIGGER fail_news BEFORE INSERT ON inbox WHEN NEW.kind='news'
                    BEGIN SELECT RAISE(ABORT, 'offline'); END""")
    monkeypatch.setattr(frontier, "_llm_transport", deepseek_transport())
    frontier.upsert_items(asyncio.run(frontier.FakeAdapter().recent(None, 20)))
    with pytest.raises(sqlite3.IntegrityError):
        asyncio.run(frontier.push_cycle(PATIENT))
    assert count() == before


def test_committed_checkin_retries_failed_projection(client, monkeypatch):
    conn = db.connect()
    observed = []

    def fail(event):
        raise RuntimeError("injected journal outage")

    with monkeypatch.context() as patch:
        patch.setattr(population, "apply_external", fail)
        assert call(client, "checkin", {"pads": 8, "request_id": "retry-projection"})["ok"]
        pending = conn.execute("SELECT id FROM ledger_events ORDER BY id LIMIT 1").fetchone()[0]
        assert ledger.latest(PATIENT, "x_pads")["value"] == 8
        assert all(e["id"] != pending for e in bus.recent())

    def subscriber(event):
        if event["id"] == pending:
            committed = conn.execute("SELECT count(*) FROM transitions WHERE event_id=? AND field='level'", (pending,))
            observed.append((committed.fetchone()[0], event["level"]["to"]))

    unsubscribe = bus.subscribe(subscriber)
    try:
        ledger.publish_pending()
        ledger.publish_pending()
    finally:
        unsubscribe()
    assert observed == [(1, 4)] and not conn.execute("SELECT 1 FROM ledger_events").fetchone()
