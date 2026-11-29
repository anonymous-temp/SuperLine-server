"""Round 3 trial ingestion, refresh, screening, and public interfaces."""
import asyncio
from collections import Counter
from datetime import date
import json
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest

from superline import clock, ids, ledger
from superline.integrations import trials_v2 as v2
from superline.integrations.trials_v2 import records, refresh, screening, sources
from superline.tools import trials
from tests.s1_support import DEVICE, call, client, s1_home
from tests.test_contracts import validator

NCT = "NCT09000001"
CHICTR = "ChiCTR2500090000"


def study(tid=NCT, *, stamp="2026-11-17", status="RECRUITING", title="Prostatectomy exercise"):
    return {"protocolSection": {
        "identificationModule": {"nctId": tid, "briefTitle": title},
        "statusModule": {"overallStatus": status, "lastUpdatePostDateStruct": {"date": stamp}},
        "conditionsModule": {"conditions": ["Prostate Cancer"]},
        "designModule": {"designInfo": {"allocation": "NON_RANDOMIZED"}, "enrollmentInfo": {"count": 48}},
        "contactsLocationsModule": {"locations": [{"country": "China", "facility": "临江医院", "city": "临江",
                                                   "status": "RECRUITING"}]},
        "eligibilityModule": {"eligibilityCriteria": "Inclusion Criteria:\n* Prior prostatectomy\n"
                                                     "Exclusion Criteria:\n1. Active infection"},
    }}


def test_normalize_and_merge_uses_registration_and_documented_fields(tmp_db):
    first = sources.ct_record(study())
    assert first["design"]["randomized"] is False
    assert first["design"]["multicenter"] is False
    assert first["eligibility"] == {"inclusion": ["Prior prostatectomy"], "exclusion": ["Active infection"]}
    assert first["pi"] is None and {"pi", "design.masking", "contacts"} <= set(first["missing_fields"])
    store = v2.Store(tmp_db)
    assert store.upsert([first, {**first, "trial_id": NCT.lower(), "title_zh": "前列腺术后训练",
                                 "sources": ["evimed_ctgov"], "eligibility": None}]) == (1, 0)
    row = store.get(NCT.lower())
    assert row["title_zh"] == "前列腺术后训练" and row["eligibility"] == first["eligibility"]
    assert row["sources"] == ["ctgov_api_v2", "evimed_ctgov"]
    assert "title_zh" not in row["missing_fields"]
    assert store.upsert([first]) == (0, 0)
    updated = study(stamp="2026-11-19")
    del updated["protocolSection"]["eligibilityModule"]
    assert store.upsert([sources.ct_record(updated)]) == (0, 1)
    assert store.get(NCT)["eligibility"] == first["eligibility"]
    updated["protocolSection"]["eligibilityModule"] = {"eligibilityCriteria": ""}
    assert store.upsert([sources.ct_record(updated)]) == (0, 1)
    assert store.get(NCT)["eligibility"] is None
    assert records.criteria_text("Inclusion Criteria: Adults\nExclusion Criteria: None") == {
        "inclusion": ["Adults"], "exclusion": []}


def test_seed_has_138_trials_and_30_recruiting_in_china():
    rows = json.loads(v2.SEED.read_text())
    assert Counter(t["relevance_tier"] for t in rows) == {"A": 92, "B": 46}
    assert len({t["trial_id"] for t in rows}) == 138
    assert sum(t["recruiting"] == "招募中" and any(s.get("status") == "RECRUITING" for s in t["sites"] or [])
               for t in rows) >= 30
    for row in rows:
        validator("trial.v2").validate(v2.make_card(row))


async def test_incremental_refresh_partial_failures_and_no_removal(tmp_db, wall_clock):
    store = v2.Store(tmp_db)
    calls = []
    stage = 0

    def serve(req):
        calls.append(req)
        if req.url.host == "ct.test":
            if stage == 2:
                raise httpx.ConnectError("offline")
            p = req.url.params
            if stage == 0 and not p.get("pageToken"):
                return httpx.Response(200, json={"studies": [study()], "nextPageToken": "next"})
            return httpx.Response(200, json={"studies": [study(stamp="2026-11-18", status="COMPLETED")] if stage else []})
        assert req.headers["authorization"] == "Bearer test-key"
        if stage == 2:
            return httpx.Response(503)
        return httpx.Response(200, json={"code": 200, "data": {"list": [{
            "registrationNo": CHICTR, "title": "前列腺癌内分泌治疗", "status": "正在进行",
            "registrationDate": "2024-01-01", "sampleSize": "25" if stage else "24",
        }] if json.loads(req.content)["registry"] == 0 else []}})

    async def no_wait():
        pass

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
        registry = sources.RegistryClient(http, "test-key", ct_url="https://ct.test/studies",
                                          evimed_url="https://ev.test/search", ct_queries=("prostate",),
                                          evimed_queries=("前列腺癌",), ct_slot=no_wait, evimed_slot=no_wait)
        report = await refresh.run(store, registry=registry)
        assert (report["added"], report["updated"], report["failed"]) == (2, 0, 0)
        assert store.get(CHICTR)["recruiting"] == "进行中（招募状态未确认）"
        assert store.get(CHICTR)["eligibility"] is None
        assert not calls[0].url.params.get("filter.advanced")
        stage = 1
        wall_clock.set("2026-11-19T03:00:00+08:00")
        calls.clear()
        report = await refresh.run(store, registry=registry)
        assert calls[0].url.params["filter.advanced"] == "AREA[LastUpdatePostDate]RANGE[2026-11-17,MAX]"
        assert (report["added"], report["updated"], report["failed"]) == (0, 2, 0)
        assert store.get(NCT)["recruiting"] == "已完成"
        stage = 2
        timer = 0

        def elapsed():
            return timer

        async def advance(seconds):
            nonlocal timer
            timer += seconds

        budget = sources.Budget(monotonic=elapsed, wall=elapsed, sleep=advance)
        report = await refresh.run(store, registry=registry, budget=budget)
        assert report["failed"] == 3 and len(store.rows()) == 2
        assert store.watermark() == "2026-11-19"
        registry.evimed_key = None
        report = await refresh.run(store, registry=registry, budget=budget)
        assert report["errors"]["evimed:missing_key"] == 1


async def test_translation_and_assessment_cache_validation_and_retry(tmp_db, monkeypatch):
    store = v2.Store(tmp_db)
    trial = sources.ct_record(study())
    store.upsert([trial])
    patient_facts = [
        {"point": "x_tpsa", "value": 0.03, "observed_at": "2026-11-13", "source_ref": "private"},
        {"point": "point_182", "value": "根治性前列腺切除术", "observed_at": "2026-08-23"},
    ]
    monkeypatch.setattr(ledger, "facts", lambda *a, **kw: patient_facts)
    counts = Counter()
    bad = False

    def respond(req):
        body = json.loads(req.content)
        assert body["model"] == "deepseek-flash"
        assert body["response_format"] == {"type": "json_object"}
        payload = json.loads(body["messages"][-1]["content"])
        if "criteria" not in payload:
            counts["title"] += 1
            result = {"title_zh": "前列腺术后训练研究"}
            if payload["arms"]:
                result["arms_zh"] = [{"name": "训练组", "intervention": "术后训练"} for _ in payload["arms"]]
            if payload["primary_endpoints"]:
                result["primary_endpoints_zh"] = ["垫片使用量" for _ in payload["primary_endpoints"]]
        else:
            counts["screen"] += 1
            assert "private" not in req.content.decode()
            surgery = next(f for f in payload["facts"] if f["value"] == "根治性前列腺切除术")
            verdicts = [{"id": 1, "verdict": "met", "reason": "有手术记录", "needs": None, "fact_ids": [surgery["id"]]},
                        {"id": 2, "verdict": "uncertain", "reason": "缺少感染记录", "needs": "近期感染评估", "fact_ids": []}]
            result = {"criteria": verdicts, "what": "研究术后训练"}
            if bad or counts["screen"] == 1:
                result["criteria"] = verdicts[:1]
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(result)}, "finish_reason": "stop"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        model = screening.Model(http, "test-key")
        report = await screening.enrich(store, model, patient="P000043")
        assert report["translated"] == report["assessed"] == 1
        card = v2.make_card(store.get(NCT), store=store, patient="P000043")
        assert card["fit_status"] == "unknown"
        assert [(a["kind"], a["verdict"], a["effect"]) for a in card["assessment"]] == [
            ("inclusion", "met", "pass"), ("exclusion", "uncertain", "unknown")]
        assert counts == {"title": 1, "screen": 2}
        await screening.enrich(store, model, patient="P000043")
        assert counts == {"title": 1, "screen": 2}
        patient_facts[0]["source_ref"] = "other private reference"
        await screening.enrich(store, model, patient="P000043")
        assert counts["screen"] == 2
        patient_facts[0]["value"] = 0.04
        assert v2.make_card(store.get(NCT), store=store, patient="P000043")["assessment"] is None
        await screening.enrich(store, model, patient="P000043")
        assert counts == {"title": 1, "screen": 3}
        store.upsert([sources.ct_record(study(stamp="2026-11-19", title="Radical prostatectomy exercises"))])
        bad = True
        report = await screening.enrich(store, model, patient="P000043")
        assert counts == {"title": 2, "screen": 5} and report["failed"] == 1
        card = v2.make_card(store.get(NCT), store=store, patient="P000043")
        assert card["assessment"] is None and card["fit_status"] == "unknown" and "还没粗看" in card["plain"]


def test_sort_order_and_daily_slot():
    base = {"trial_id": "NCT09000001", "fit_status": "unknown", "relevance_tier": "A",
            "recruiting": "招募中", "last_update": "2026-11-18"}
    entries = [base, {**base, "fit_status": "possible", "relevance_tier": "C"},
               {**base, "fit_status": "ineligible"}, {**base, "relevance_tier": "B"},
               {**base, "recruiting": "尚未招募"}, {**base, "last_update": "2026-11-19"}]
    assert sorted(entries, key=v2.sort_key) == [entries[i] for i in (1, 5, 0, 4, 3, 2)]
    assert refresh.daily_slot(clock._parse("2026-11-20T02:59:00+08:00"), 3) == date(2026, 11, 19)
    assert refresh.daily_slot(clock._parse("2026-11-20T03:00:00+08:00"), 3) == date(2026, 11, 20)


def test_foryou_mcp_detail_and_push_use_v2(client):
    url = urlsplit(client.get("/app/v1/page-link", params={"page": "foryou"}, headers=DEVICE).json()["url"])
    assert client.get(f"{url.path}?{url.query}").is_success
    cards = client.get("/m/api/foryou").json()["trials"]
    assert len(cards) == 3
    for card in cards:
        validator("trial.v2").validate(card)
    card = client.get("/m/api/foryou?trial_id=NCT04972669").json()["trial"]
    validator("trial.v2").validate(card)
    assert card["fit_status"] == "unknown" and card["eligibility"]["inclusion"]
    result = call(client, "trial_match_result", {"trial_id": card["trial_id"]})
    assert result["data"]["trial"]["trial_id"] == card["trial_id"]
    push = client.get(f"/app/v1/cards/{result['card']}", headers=DEVICE).json()
    assert push["type"] == "push.trial"
    validator("trial.v2").validate(push["data"])
    assert push["data"]["eligibility"] == card["eligibility"]
    assert call(client, "condition_record", {"spec_id": "prostate_post_rp", "request_id": "record-condition"})["ok"]
    listing = call(client, "trial_prescreen", {"limit": 2})
    assert len(listing["data"]["trials"]) == 2
    assert all("fit_status" in t and "plain" in t and "eligibility" not in t for t in listing["data"]["trials"])


async def test_c_tier_is_stored_but_hidden_by_default(tmp_db, monkeypatch):
    store = v2.Store(tmp_db)
    store.upsert([{**sources.ct_record(study(title="Prostate cancer observational study")), "relevance_tier": "C"}])
    monkeypatch.setattr(v2, "catalogue", lambda: store)
    assert store.get(NCT)["relevance_tier"] == "C"
    assert trials.trials_view("P000043")["trials"] == []
    result = await trials.trial_match_result(SimpleNamespace(patient="P000043"), {"trial_id": NCT})
    assert result["data"]["trial"]["trial_id"] == NCT


async def test_scheduled_refresh_once_per_slot_and_manual_trigger(tmp_db, s1_home, monkeypatch, wall_clock):
    store = v2.Store(tmp_db)
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"studies": []})

    async def no_wait():
        pass

    def registry(client, key, **kwargs):
        return sources.RegistryClient(client, key, ct_queries=("prostate",), ct_slot=no_wait, **kwargs)

    async_client = httpx.AsyncClient
    monkeypatch.setattr(refresh.httpx, "AsyncClient",
                        lambda **kwargs: async_client(transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(refresh, "RegistryClient", registry)
    monkeypatch.setattr(refresh, "_read_key", lambda _: None)
    monkeypatch.setattr(refresh, "catalogue", lambda: store)
    wall_clock.set("2026-11-20T03:00:00+08:00")
    report = await refresh.execute("refresh", hour=3)
    assert report["errors"] == {"evimed:missing_key": 1, "model:missing_key": 1}
    assert len(calls) == 1
    assert await refresh.execute("refresh", hour=3) == {"skipped": "daily_slot_complete"}
    with refresh.maintenance_lock() as locked:
        assert locked
        manual = asyncio.create_task(refresh.execute("refresh"))
        await asyncio.sleep(0)
        assert not manual.done()
    assert (await asyncio.wait_for(manual, 2))["sources"]["ctgov"]["status"] == "succeeded"
    wall_clock.set("2026-11-21T03:00:00+08:00")
    await refresh.execute("refresh", hour=3)
    assert len(calls) == 3
    assert [entry["daily_slot"] for entry in store.status()] == ["2026-11-21", None, "2026-11-20"]


@pytest.mark.parametrize(("verdict", "needs", "effect", "status"), [
    ("met", None, "blocks", "ineligible"),
    ("uncertain", "近期感染检查", "unknown", "unknown"),
    ("not_met", None, "pass", "possible"),
])
def test_assessment_effect_drives_card(verdict, needs, effect, status, tmp_db, monkeypatch):
    row = sources.ct_record(study())
    store = v2.Store(tmp_db)
    facts = [{"value": "根治性前列腺切除术"}]
    if verdict != "uncertain":
        facts.append({"value": "有活动性感染" if verdict == "met" else "无活动性感染"})
    monkeypatch.setattr(screening, "facts_for", lambda _: facts)
    criteria = screening.criteria_for(row)
    data = {"what": "研究术后训练", "criteria": [
        {"id": 2, "verdict": verdict, "reason": "按近期感染评估判定", "needs": needs,
         "fact_ids": [] if verdict == "uncertain" else [2]},
        {"id": 1, "verdict": "met", "reason": "有手术记录", "needs": None, "fact_ids": [1]}]}
    result = screening.validate_screen(data, criteria, facts)
    key = screening.assessment_key(row, criteria, records.digest(facts))
    store.save_assessment("P000043", NCT, key, result)
    card = v2.make_card(row, store=store, patient="P000043")
    assert card["fit_status"] == status and card["assessment"][1]["effect"] == effect
    assert v2.make_card(row, store=store, patient="P000044")["assessment"] is None
    changed = sources.ct_record(study())
    changed["eligibility"]["exclusion"] = ["During active infection"]
    assert v2.make_card(changed, store=store, patient="P000043")["assessment"] is None
    data["criteria"][0]["id"] = 1
    with pytest.raises(ValueError):
        screening.validate_screen(data, criteria, facts)


async def test_evimed_nct_discovery_uses_full_china_registry_record(tmp_db):
    store = v2.Store(tmp_db)
    requests = []

    def respond(req):
        requests.append(req)
        if req.method == "POST":
            registry = json.loads(req.content)["registry"]
            body = [{"registrationNo": NCT.lower(), "title": "前列腺术后训练", "status": "recruiting",
                     "sampleSize": "15"}] if registry else []
            return httpx.Response(200, json={"code": 200, "data": {"list": body}})
        if req.url.params.get("filter.ids") == NCT:
            return httpx.Response(200, json={"studies": [study()]})
        return httpx.Response(200, json={"studies": []})

    async def no_wait():
        pass

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        registry = sources.RegistryClient(http, "test-key", ct_queries=("prostate",), evimed_queries=("前列腺癌",),
                                          ct_slot=no_wait, evimed_slot=no_wait)
        report = await refresh.run(store, registry=registry)
        assert (report["added"], report["updated"], report["failed"]) == (1, 0, 0)
        assert [(req.url.path, req.url.params.get("filter.ids")) for req in requests if req.method == "GET"] == [
            ("/api/v2/studies", None), ("/api/v2/studies", NCT),
        ]
        row = store.get(NCT)
        assert row["title_zh"] == "前列腺术后训练" and row["enrollment"] == 48
        assert row["eligibility"]["exclusion"] == ["Active infection"]
        assert row["sources"] == ["ctgov_api_v2", "evimed_ctgov"]


async def test_translation_gets_lock_between_screening_batches(tmp_db, s1_home, monkeypatch):
    store = v2.Store(tmp_db)
    source_rows = [sources.ct_record(study(f"NCT0900000{i}", title=f"Radical prostatectomy study {i}"))
                   for i in range(1, 6)]
    store.upsert(source_rows)
    monkeypatch.setattr(refresh, "catalogue", lambda: store)
    monkeypatch.setattr(refresh, "_read_key", lambda _: "test-key")
    monkeypatch.setattr(refresh, "LOCK_RETRY_S", 0.001, raising=False)
    screen_started, finish_screen = asyncio.Event(), asyncio.Event()
    calls = []

    async def respond(request):
        payload = json.loads(json.loads(request.content)["messages"][-1]["content"])
        if "criteria" in payload:
            calls.append("screen")
            if calls == ["screen"]:
                screen_started.set()
                await finish_screen.wait()
            result = {"what": "术后训练", "criteria": [
                {"id": criterion["id"], "verdict": "uncertain", "reason": "信息不足",
                 "needs": "近期评估", "fact_ids": []}
                for criterion in payload["criteria"]
            ]}
        else:
            calls.append("title")
            assert "facts" not in payload
            result = {"title_zh": "前列腺癌研究"}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(result)}}]})

    async_client = httpx.AsyncClient
    monkeypatch.setattr(refresh.httpx, "AsyncClient",
                        lambda **kwargs: async_client(transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(screening, "facts_for", lambda patient: [{"field": "年龄", "value": 68}]
                        if patient == "P000043" else [])
    assess = asyncio.create_task(refresh.execute("assess"))
    await asyncio.wait_for(screen_started.wait(), 2)
    translate = asyncio.create_task(refresh.execute("translate"))
    await asyncio.sleep(0)
    assert not translate.done()
    finish_screen.set()
    assessed, translated = await asyncio.wait_for(asyncio.gather(assess, translate), 3)
    assert assessed["assessed"] == translated["translated"] == 5
    assert calls == ["screen"] * 2 + ["title"] * 5 + ["screen"] * 3
    assert store.conn.execute("SELECT count(*) FROM trial_v2_translations").fetchone()[0] == 5
    assert {entry["result"]["failed"] for entry in store.status()} == {0}
