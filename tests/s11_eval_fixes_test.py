"""Regression coverage for the Round 3 dialogue review."""
import asyncio
from datetime import date

from superline import clock, db, ledger
from superline.appapi import uploads
from superline.appapi.lab_items import point_for, verified_items
from superline.hospital import bookings
from superline.integrations.trials_v2 import screening, view
from superline.tools import memory, memory_mirror
from superline.tools.registry import ToolContext
from tests.s1_support import DEVICE, PATIENT, call, client, s1_home
from tests.s89_support import decide, install_upstreams, item, upload


def test_closed_day_and_proposal_alternatives(client):
    day = "2026-11-22"
    result = call(client, "sched_constraints", {"date": day, "services": ["lab"]})["data"]
    assert result["open"] is False and result["available_times"]["lab"] == []
    assert "周日" in result["closed_reason"]
    assert "周日" in call(client, "sched_rollout", {"date": day, "services": ["lab"]})["say"]
    reply = call(client, "booking_propose", {
        "items": [{"service": "lab", "date": day, "time": "07:30"}], "request_id": "s11-sunday"})
    error = reply["error"]
    assert error["code"] == "invalid_argument" and "周日" in error["message"] and "11 月 23 日" in error["message"] and "2026-11-23" not in error["message"]
    available = bookings.slots("lab", date(2026, 11, 23))
    assert error["available_times"] == [{"date": item["date"], "time": item["time"]} for item in available[:3]]


def test_seeded_history_and_snapshot_dates(client, wall_clock):
    wall_clock.set("2026-11-20T08:00:00+08:00")
    snapshot = call(client, "patient_snapshot")["data"]
    injection = snapshot["next_injection"]
    assert injection["date"] == "2026-11-19" and injection["drug"] == "曲普瑞林"
    assert call(client, "health_overview")["data"]["due"]["next_injection"] == injection
    assert call(client, "today")["data"]["next_injection"] == injection["date"]
    assert call(client, "sched_constraints")["data"]["next_injection"] == injection["date"]
    for scale in snapshot["scales_due"]:
        if scale["name"] == "ICIQ-SF":
            assert f"{scale['due']} 到期（上次填 {scale['last_done']}）" in snapshot["text"]
    facts = ledger.facts(PATIENT)
    assert all(fact["recorded_at"] <= clock.real.iso() and "虚构" not in (fact["source_text"] or "") for fact in facts)
    assert any(fact["point"] == "point_182" and fact["observed_at"] == "2026-08-23"
               and fact["value"] == "机器人辅助根治性前列腺切除术" for fact in facts)


def test_seed_migrates_existing_timestamps_and_history_once(client, wall_clock):
    from superline.ledger.seed import seed

    wall_clock.set("2026-11-20T08:00:00+08:00")
    future = "2026-12-09T04:39:49+08:00"
    conn = db.connect()
    conn.execute("DELETE FROM meta WHERE key='s11_seed_history'")
    conn.execute("DELETE FROM facts WHERE patient=? AND point IN ('point_182','x_injection')", (PATIENT,))
    conn.execute("""UPDATE facts SET recorded_at=?,source_text='补充（虚构）'
        WHERE patient=? AND point='x_tpsa' AND source_kind='seed'""", (future, PATIENT))
    conn.execute("""INSERT INTO bookings(id,patient,service,date,time,status,created_at)
        VALUES('LJOLD',?,'lab','2026-12-10','09:00','booked',?)""", (PATIENT, future))
    conn.execute("""INSERT INTO facts(patient,point,value_json,observed_at,recorded_at,source_kind,source_ref)
        VALUES(?,'x_booking','"LJOLD"','2026-12-09',?,'booking','LJOLD')""", (PATIENT, future))
    seed()
    seed()
    assert len(ledger.facts(PATIENT, "x_injection")) == len(ledger.facts(PATIENT, "point_182")) == 1
    assert ledger.latest(PATIENT, "x_tpsa")["source_text"] == "既往记录"
    booking = bookings.list_bookings(PATIENT)[0]
    assert booking["created_at"] == clock.real.iso() and booking["date"] == "2026-12-10"
    assert ledger.latest(PATIENT, "x_booking")["observed_at"] == "2026-11-20"


def test_checkin_conflict_lists_all_daily_items_without_invalidating_screening(client):
    before = screening.facts_for(PATIENT)
    first = call(client, "checkin", {"pads": 4, "nocturia": 2, "pfmt_sets": 1, "request_id": "s11-checkin-a"})
    repeat = call(client, "checkin", {"pads": 5, "request_id": "s11-checkin-b"})
    assert first["ok"] and repeat["data"]["status"] == "already_recorded"
    assert {row["point"] for row in repeat["data"]["existing_items"]} == {"x_pads", "x_nocturia", "x_pfmt_sets"}
    assert "4 片" in repeat["say"] and "2 次" in repeat["say"] and "1 组" in repeat["say"]
    assert screening.facts_for(PATIENT) == before
    ledger.add_fact(PATIENT, "x_tpsa", 0.05, None, "lab")
    assert screening.facts_for(PATIENT) != before


async def test_slow_cold_memory_and_normalized_duplicate(s1_home, monkeypatch):
    adapter = memory._adapter()
    original = adapter.remember
    writes = []

    async def slow(*args, **kwargs):
        await asyncio.sleep(5)

    async def remember(*args, **kwargs):
        writes.append(args)
        return await original(*args, **kwargs)

    monkeypatch.setattr(adapter, "list", slow)
    monkeypatch.setattr(adapter, "remember", remember)
    ctx = ToolContext(PATIENT, "s11-remember-a")
    try:
        cold = await asyncio.wait_for(memory.mem_recall(ctx, {"query": "京剧"}), .3)
        assert cold["data"]["items"] == [] and cold["data"]["syncing"]
        first = await memory.mem_remember(ctx, {"text": "喜欢听京剧。"})
        row = memory_mirror.state(PATIENT)
        original_line = memory_mirror.active(row["snapshot"])[0]
        paraphrased = {key: value for key, value in original_line.items() if key != "remember_key"}
        paraphrased["text"] = "平时爱听京剧"
        memory_mirror.finish_pull(PATIENT, row["revision"], {"groups": {original_line["category"]: [paraphrased]}})
        repeat = await memory.mem_remember(ToolContext(PATIENT, "s11-remember-b"), {"text": " 喜欢听 京剧. "})
        assert first["data"]["status"] == repeat["data"]["status"] == "remembered" and len(writes) == 1
        assert repeat["say"] == "这句话已记过。"
    finally:
        await memory.close_context_cache()


def test_psa_aliases_verify_the_source_row():
    import json

    for name in ("总前列腺特异抗原", "前列腺特异抗原", "前列腺特异性抗原"):
        assert point_for(name) == "x_tpsa"
        model = json.dumps({"items": [item(name, "0.08", "ng/mL")]})
        for source, writable in [(name, True), ("游离" + name, False), ("fPSA/tPSA", False)]:
            text = f"采样日期 2026-11-17\n{source} 0.08 ng/mL"
            items, _, _ = verified_items(text, model)
            assert items[0]["writable"] is writable


def test_declined_upload_can_be_resubmitted_without_reopening_old_proposal(client, monkeypatch):
    install_upstreams(monkeypatch)
    first = upload(client)
    assert first["status"] == "pending"
    assert decide(client, first, "decline").json()["decision"] == "decline"
    second = upload(client)
    assert second["status"] == "pending" and second["proposal_id"] != first["proposal_id"]
    assert upload(client)["proposal_id"] == second["proposal_id"]
    assert decide(client, first).status_code == 403
    assert decide(client, second).json()["receipt"]["written"] == 4
    assert upload(client)["status"] == "confirm"


def test_legacy_lab_import_migration_preserves_decision_receipt(client, monkeypatch):
    install_upstreams(monkeypatch)
    first = upload(client)
    receipt = decide(client, first, "decline").json()["receipt"]
    with db.tx() as conn:
        conn.execute("ALTER TABLE lab_imports RENAME TO lab_imports_current")
        legacy = uploads.SCHEMA.replace("validation_version INTEGER NOT NULL DEFAULT 0", "UNIQUE(patient, digest)")
        conn.execute(legacy)
        conn.execute("""INSERT INTO lab_imports SELECT doc_id,patient,digest,proposal_id,card_id,items_json,
                        unmatched_json,entries_json,expires_wall,decision,result_json FROM lab_imports_current""")
        conn.execute("DROP TABLE lab_imports_current")
    uploads.init()
    assert decide(client, first, "decline").json()["receipt"] == receipt
    assert upload(client)["proposal_id"] != first["proposal_id"]


def test_prescreen_summary_keeps_registry_study_type_and_criteria():
    from superline.integrations import trials_v2

    row = trials_v2.normalize({"trial_id": "NCT04972669", "design": {"study_type": "OBSERVATIONAL"},
                               "eligibility": {"inclusion": ["A", "B", "C"], "exclusion": ["D", "E"]}})
    brief = view.summary(view.make_card(row))
    assert brief["study_type"] == "观察性研究"
    assert set(brief["key_criteria"]) == {"inclusion", "exclusion"}
    assert sum(map(len, brief["key_criteria"].values())) == 3
    missing = view.summary(view.make_card(trials_v2.normalize({"trial_id": "NCT04972669"})))
    assert missing["study_type"] == missing["key_criteria"] == "登记里没写"


def test_trial_waits_for_confirmation_with_a_patient_card(client):
    reply = call(client, "trial_match_start", {"trial_id": "NCT04972669", "request_id": "s11-trial"})
    assert reply["ok"] and reply["data"]["status"] == "awaiting_confirmation"
    card = client.get("/app/v1/cards/" + reply["cards"][0], headers=DEVICE).json()
    assert card["type"] == "confirm.trial" and card["data"]["trial_id"] == "NCT04972669"
    assert not call(client, "trial_match_result")["data"]["runs"]
