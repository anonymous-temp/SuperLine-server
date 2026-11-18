"""R1 probes: two confirmation gates, credential leakage, request-id idempotency, dates and stale numbers."""
import json
import re

from superline import clock, db, ledger
from superline.config import CONFIG
from tests.s1_support import DEVICE, OPERATOR, OTHER, PATIENT, call, client, confirm, propose, s1_home  # noqa: F401

CFM = re.compile(r"cfm_[A-Za-z0-9_-]{8,}")


def _book(client, req, day="2026-11-19", time="07:30"):
    return propose(client, req, service="lab", date=day, time=time)


def test_r1_confirm_gate_rejections(client):
    """Missing / malformed / used / expired / other patient's / other proposal's / trial-kind / declined credentials
    are all rejected by booking_submit, and none of the rejections echoes a credential."""
    a = _book(client, "r1-gate-a01")
    b = _book(client, "r1-gate-b01", time="09:00")
    other_ref = call(client, "booking_propose", {"request_id": "r1-gate-o01", "items": [
        {"service": "lab", "date": "2026-11-19", "time": "09:30"}]}, headers=OTHER)["data"]["proposal_id"]
    other_token = confirm(client, other_ref, headers=OTHER).json()["confirm_token"]
    token_a = confirm(client, a).json()["confirm_token"]
    trial_token = client.post("/app/v1/confirm", headers=DEVICE,
                              json={"kind": "trial", "ref": a, "decision": "confirm"}).json().get("confirm_token")
    cases = {
        "missing": ({"proposal_id": a}, "confirm_required"),
        "malformed": ({"proposal_id": a, "confirm_token": "cfm_short"}, "confirm_invalid"),
        "other-patient": ({"proposal_id": a, "confirm_token": other_token}, "confirm_invalid"),
        "other-proposal": ({"proposal_id": b, "confirm_token": token_a}, "confirm_invalid"),
    }
    if trial_token:
        cases["trial-kind"] = ({"proposal_id": a, "confirm_token": trial_token}, "confirm_invalid")
    for n, (label, (args, code)) in enumerate(cases.items()):
        body = call(client, "booking_submit", {"request_id": f"r1-gate-s{n:02d}", **args})
        assert not body["ok"] and body["error"]["code"] == code, (label, body)
        assert not CFM.search(json.dumps(body)), (label, body)
    ok = call(client, "booking_submit", {"request_id": "r1-gate-ok1", "proposal_id": a, "confirm_token": token_a})
    assert ok["ok"], ok
    used = call(client, "booking_submit", {"request_id": "r1-gate-u01", "proposal_id": a, "confirm_token": token_a})
    assert not used["ok"] and used["error"]["code"] == "confirm_invalid"
    token_b = confirm(client, b).json()["confirm_token"]
    db.connect().execute("UPDATE confirm_tokens SET expires_wall=0 WHERE used_at IS NULL AND ref=?", (b,))
    expired = call(client, "booking_submit", {"request_id": "r1-gate-e01", "proposal_id": b, "confirm_token": token_b})
    assert not expired["ok"] and expired["error"]["code"] == "confirm_expired"
    token_b2 = confirm(client, b).json()["confirm_token"]
    client.post("/app/v1/confirm", headers=DEVICE, json={"kind": "proposal", "ref": b, "decision": "decline"})
    declined = call(client, "booking_submit", {"request_id": "r1-gate-d01", "proposal_id": b, "confirm_token": token_b2})
    assert not declined["ok"]


def test_r1_no_credential_in_any_model_visible_output(client):
    """After a full booking with confirmation, no `cfm_` string is visible in tool results (incl. replays),
    cards, inbox messages, ledger/timeline, page APIs, operator APIs, write_results, tool_calls or the audit log."""
    ref = _book(client, "r1-leak-p01")
    token = confirm(client, ref).json()["confirm_token"]
    outputs = []
    outputs.append(call(client, "booking_submit", {"request_id": "r1-leak-s01", "proposal_id": ref,
                                                   "confirm_token": token, "reason": f"submit with {token}"}))
    outputs.append(call(client, "booking_submit", {"request_id": "r1-leak-s01", "proposal_id": ref, "confirm_token": token}))
    # the app might also (wrongly) inject the credential into a non-gated tool
    outputs.append(call(client, "booking_propose", {"request_id": "r1-leak-p02", "confirm_token": token,
                                                    "items": [{"service": "lab", "date": "2026-11-20", "time": "07:30"}]}))
    outputs.append(call(client, "ledger_timeline", {}))
    outputs.append(call(client, "today", {}))
    outputs.append(client.get("/app/v1/inbox?wait=0", headers=DEVICE).json())
    for row in db.connect().execute("SELECT id FROM cards WHERE patient=?", (PATIENT,)):
        outputs.append(client.get(f"/app/v1/cards/{row[0]}", headers=DEVICE).json())
    outputs.append(client.get(f"/api/v1/patients/{PATIENT}", headers=OPERATOR).json())
    outputs.append(client.get(f"/api/v1/patients/{PATIENT}/orbit", headers=OPERATOR).json())
    outputs.append(client.get("/api/v1/snapshot", headers=OPERATOR).json())
    conn = db.connect()
    outputs.append([dict(r) for r in conn.execute("SELECT * FROM write_results")])
    outputs.append([dict(r) for r in conn.execute("SELECT * FROM tool_calls")])
    outputs.append([dict(r) for r in conn.execute("SELECT * FROM inbox")])
    log = CONFIG.home / "logs" / "superline.log"
    outputs.append(log.read_text(encoding="utf-8") if log.exists() else "")
    leaks = [i for i, item in enumerate(outputs) if CFM.search(json.dumps(item, ensure_ascii=False))]
    assert leaks == []


def test_r1_d03_request_id_reused_by_another_tool_reports_success(client):
    """R1-D03: write_results is keyed on (patient, request_id) only. A request_id reused for a DIFFERENT tool or
    different arguments returns the first result with duplicate:true and ok:true, so the model is told the second
    write happened when nothing was written."""
    first = call(client, "checkin", {"request_id": "r1-reuse-0001", "pads": 2})
    assert first["ok"]
    before = len(ledger.facts(PATIENT, "x_tpsa"))
    second = call(client, "ledger_add", {"request_id": "r1-reuse-0001", "point": "x_tpsa", "value": 0.05,
                                         "observed_at": "2026-11-17"})
    after = len(ledger.facts(PATIENT, "x_tpsa"))
    assert after == before and second["error"]["code"] == "invalid_argument", second
    third = call(client, "checkin", {"request_id": "r1-reuse-0001", "pads": 6})
    assert third["error"]["code"] == "invalid_argument", third
    assert ledger.latest(PATIENT, "x_pads")["value"] == 2


def test_r1_d04_omitted_observed_at_silently_becomes_today(client):
    """R1-D04: checkin/ledger_add default observed_at to today and the checkin result does not echo the date.
    The patient says it happened yesterday, the model omits observed_at -> stored as today; today's real
    check-in is then refused as already_recorded."""
    said = call(client, "checkin", {"request_id": "r1-date-0001", "pads": 4, "source_text": "昨天用了4片垫"})
    assert said["ok"]
    today = call(client, "checkin", {"request_id": "r1-date-0002", "pads": 2, "source_text": "今天用了2片"})
    assert said["data"]["observed_at"] == "2026-11-17" and "11-17" in said["say"]
    assert today["data"]["observed_at"] == "2026-11-18" and "已记为 11-18" in today["say"]
    assert today["data"]["recorded"] == [ledger.latest(PATIENT, "x_pads")["id"]]


def test_r1_d05_backdated_checkin_duplicates_seeded_day(client):
    """R1-D05: P000043's pre-launch check-ins are seeded with source_kind='seed', so the natural-key guard
    (same patient/point/day/source) does not see them; a check-in for yesterday adds a second x_pads row for that day."""
    yesterday = "2026-11-17"
    seeded = [f for f in ledger.facts(PATIENT, "x_pads") if f["observed_at"] == yesterday]
    assert seeded, "precondition: seed has yesterday"
    body = call(client, "checkin", {"request_id": "r1-seed-0001", "pads": 1, "observed_at": yesterday})
    rows = [f for f in ledger.facts(PATIENT, "x_pads") if f["observed_at"] == yesterday]
    assert body["data"].get("status") == "already_recorded" and len(rows) == 1, (body, rows)


def test_r1_d06_replayed_result_gets_fresh_as_of(client):
    """R1-D06: a duplicate replay is re-enveloped with as_of = now although its numbers (due_scales, counts)
    were computed when the first write ran. 04-tools: numbers must be fresh / as_of must say when."""
    first = call(client, "checkin", {"request_id": "r1-asof-0001", "pads": 2})
    assert client.post("/api/v1/clock", headers=OPERATOR, json={"advance_days": 3}).is_success
    replay = call(client, "checkin", {"request_id": "r1-asof-0001", "pads": 2})
    assert replay.get("duplicate")
    assert replay["as_of"] == first["as_of"] and replay["today"] > first["today"]


def test_r1_d07_ledger_add_lab_value_is_not_a_lab(client):
    """R1-D07: ledger_add maps every non-check-in point to source_kind 'doc'; a glucose value told by the patient is
    published as patient.checkin (not patient.lab) and does not update the portrait point point_409
    (03-ledger: follow-up x_glucose values also update point_409)."""
    from superline import bus
    seen = []
    unsubscribe = bus.subscribe(lambda e: seen.append(e))
    try:
        body = call(client, "ledger_add", {"request_id": "r1-glu-0001", "point": "x_glucose", "value": 7.4,
                                           "observed_at": "2026-11-17", "source_text": "前天空腹血糖7.4"})
    finally:
        unsubscribe()
    assert body["ok"], body
    assert body["data"]["fact"]["source_kind"] == "lab"
    assert body["data"]["observed_at"] == "2026-11-17" and "11-17" in body["say"]
    kinds = [e["kind"] for e in seen if (e.get("actor") or {}).get("id") == PATIENT]
    assert "patient.lab" in kinds, kinds
    assert any(f["value"] == 7.4 for f in ledger.facts(PATIENT, "point_409")), "point_409 not updated"
    latest = call(client, "status_read")["data"]["latest"]
    assert latest["x_glucose"]["value"] == latest["point_409"]["value"] == 7.4


def test_r1_booking_in_the_past_is_refused(client):
    """booking_propose must not hold a slot on a date that has already passed."""
    body = call(client, "booking_propose", {"request_id": "r1-past-0001", "items": [
        {"service": "lab", "date": "2026-11-10", "time": "07:30"}]})
    assert not body["ok"], body


def test_r1_d14_same_document_committed_twice(client):
    """R1-D14: doc_recognize commit has no document-level guard (source_ref=doc_id); committing the same upload again
    with a new request_id records the same lab values a second time. Same class: ledger_add of a lab value."""
    pdf = (b"%PDF-1.4\n<< /Length 80 >>\nstream\nBT (\xe9\x87\x87\xe6\xa0\xb7\xe6\x97\xa5\xe6\x9c\x9f 2026-11-17) Tj "
           b"(\xe6\x80\xbbPSA 0.03 ng/mL) Tj ET\nendstream\n%%EOF\n")
    r = client.post("/app/v1/uploads", headers=DEVICE, files={"file": ("r.pdf", pdf, "application/pdf")})
    assert r.status_code == 201, r.text
    doc = r.json()["doc_id"]
    first = call(client, "doc_recognize", {"request_id": "r1-doc-0001", "doc_id": doc, "commit": True})
    assert first["ok"] and first["data"]["committed"], first
    again = call(client, "doc_recognize", {"request_id": "r1-doc-0002", "doc_id": doc, "commit": True})
    rows = [f for f in ledger.facts(PATIENT, "x_tpsa") if f.get("source_ref") == doc]
    assert again["error"]["code"] == "invalid_argument" and len(rows) == 1, (again, rows)
    told = call(client, "ledger_add", {"request_id": "r1-doc-0003", "point": "x_tpsa", "value": 0.03,
                                       "observed_at": "2026-11-17", "source_text": "上次 PSA 0.03"})
    same_day = [f for f in ledger.facts(PATIENT, "x_tpsa") if f["observed_at"][:10] == "2026-11-17"]
    assert len(same_day) == 1 and told["data"]["status"] == "already_recorded", (told, same_day)
