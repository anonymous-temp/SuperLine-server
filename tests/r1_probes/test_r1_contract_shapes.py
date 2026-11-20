"""R1 probes: live objects (events, batches, cards, messages, tool results, facts, star binaries) against
contracts/schemas and docs/contracts."""
import json
import struct

import jsonschema
import pytest

from superline import bus, db, population
from superline.config import ROOT
from tests.s1_support import DEVICE, OPERATOR, PATIENT, call, client, confirm, propose, s1_home  # noqa: F401

# banned product words from docs/contracts/00-names.md, spelled as escapes so tests/test_names.py stays green
BANNED_WORDS = ("\u5c9b", "\u5c0f\u6ee1", "\u6f14\u793a")
SCHEMAS = {name: json.loads((ROOT / f"contracts/schemas/{name}.schema.json").read_text())
           for name in ("event", "batch", "card", "message", "tool-result", "fact")}


from tests.test_contracts import REG


def _errors(schema, value):
    return [e.message[:160] for e in jsonschema.Draft202012Validator(SCHEMAS[schema], registry=REG).iter_errors(value)]


@pytest.fixture
def busy(client, wall_clock):
    """Drive every producer once: check-in, scale, lab report, booking, reminder, forecast, memory, news, clock."""
    seen = []
    unsubscribe = bus.subscribe(seen.append)
    results = []
    results.append(call(client, "checkin", {"request_id": "r1-shape-001", "pads": 1, "nocturia": 1}))
    results.append(call(client, "scale_submit", {"request_id": "r1-shape-002", "scale": "ICIQ", "answers": {
        "point_627": "是", "point_629": "约每天一次（3分）"}}))
    ref = propose(client, "r1-shape-003", service="lab", date="2026-11-19", time="07:30")
    token = confirm(client, ref).json()["confirm_token"]
    results.append(call(client, "booking_submit", {"request_id": "r1-shape-004", "proposal_id": ref, "confirm_token": token}))
    results.append(call(client, "reminder_set", {"request_id": "r1-shape-005", "at": "2026-11-18T20:00:00+08:00", "text": "早点睡"}))
    results.append(call(client, "forecast", {"pfmt_sets_per_day": 3}))
    results.append(call(client, "mem_remember", {"request_id": "r1-shape-006", "text": "喜欢别人叫他老周"}))
    results.append(call(client, "status_read", {}))
    results.append(call(client, "today", {}))
    results.append(call(client, "trial_prescreen", {}))
    results.append(call(client, "news_for_me", {}))
    assert client.post("/api/v1/clock", headers=OPERATOR, json={"advance_days": 2.2}).is_success
    wall_clock.set("2026-11-20T12:00:00+08:00")
    assert client.get("/app/v1/inbox?wait=2", headers=DEVICE).json()["messages"]
    unsubscribe()
    return seen, results


def test_r1_events_match_schema(busy):
    seen, _ = busy
    bad = {}
    for event in seen:
        errors = _errors("event", event)
        if errors:
            bad.setdefault(event["kind"], errors[:3])
    assert bad == {}


def test_r1_app_events_text_and_names(busy):
    """02-events: text follows 00-names (no names except 周叔 for P000043 app events); data < 1 KB."""
    seen, _ = busy
    problems = []
    for event in seen:
        if len(json.dumps(event.get("data", {}), ensure_ascii=False).encode()) >= 1024:
            problems.append(("data>1KB", event["kind"]))
        for word in ("周建国", *BANNED_WORDS):
            if word in event.get("text", ""):
                problems.append(("word", word, event["kind"], event["text"]))
    assert problems == []


def test_r1_tool_results_cards_messages_match_schema(client, busy):
    _, results = busy
    bad = []
    for body in results:
        errors = _errors("tool-result", body)
        if errors:
            bad.append(("tool-result", errors[:2]))
    for row in db.connect().execute("SELECT id FROM cards WHERE patient=?", (PATIENT,)):
        card = client.get(f"/app/v1/cards/{row[0]}", headers=DEVICE).json()
        card = {k: v for k, v in card.items() if k not in ("server_time", "today")}
        errors = _errors("card", card)
        if errors:
            bad.append(("card", card["type"], errors[:2]))
    for message in client.get("/app/v1/inbox?wait=0", headers=DEVICE).json()["messages"]:
        errors = _errors("message", message)
        if errors:
            bad.append(("message", message["kind"], errors[:2]))
    assert bad == []


def test_r1_facts_match_schema(client, busy):
    facts = call(client, "ledger_query", {"limit": 50})["data"]["facts"]
    bad = [(f["point"], _errors("fact", f)[:2]) for f in facts if _errors("fact", f)]
    assert bad == []


def test_r1_batches_match_schema(client, busy):
    state = population.get_state()
    state.stream.seal()
    with state.lock:
        batches = [*state.stream.history, *state.stream.pending][-50:]
    bad = [(b["seq"], _errors("batch", b)[:2]) for b in batches if _errors("batch", b)]
    assert batches and bad == []


def test_r1_star_binary_format(client):
    body = client.get("/api/v1/stars/overview.bin?mode=level", headers=OPERATOR).content
    magic, version, count, stride = struct.unpack_from("<4I", body)
    assert (magic, version, stride) == (0x534C5354, 1, 20) and len(body) == 16 + count * stride
    numbers = {struct.unpack_from("<I", body, 16 + i * 20 + 12)[0] for i in range(count)}
    assert 43 in numbers
    group = struct.unpack_from("<B", body, 16 + 0 * 20 + 16)[0]
    cluster = client.get(f"/api/v1/stars/cluster.bin?mode=level&group={group}", headers=OPERATOR).content
    assert struct.unpack_from("<4I", cluster)[0] == 0x534C5354
    doctors = client.get("/api/v1/doctors/overview.bin", headers=OPERATOR).content
    assert struct.unpack_from("<4I", doctors)[3] == 20


def test_r1_wm_outputs_match_schema(client):
    """S3: /wm/v1/predict and the streamed lines validate against predict / predict-line schemas."""
    from tests.test_contracts import validator
    body = {"patient": PATIENT, "weeks": 16, "n": 200, "scenario": {"pfmt_sets_per_day": 3}}
    r = client.post("/wm/v1/predict", headers=OPERATOR, json=body)
    assert r.status_code == 200, r.text
    text = r.text.strip()
    if r.headers.get("content-type", "").startswith("application/json"):
        result = r.json()
        result = {k: v for k, v in result.items() if k not in ("server_time", "today")}
        errors = [e.message[:160] for e in validator("predict").iter_errors(result)]
    else:
        errors = []
        for line in text.splitlines():
            item = json.loads(line)
            item = {k: v for k, v in item.items() if k not in ("server_time", "today")}
            errors += [e.message[:160] for e in validator("predict-line").iter_errors(item)]
    assert errors == []
