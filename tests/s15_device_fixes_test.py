"""Device regressions through the patient APIs and offline upstream transports."""
import json
from urllib.parse import urlsplit

import httpx

from superline import bus, clock, db
from superline.config import CONFIG
from superline.integrations import frontier, matching, trials_catalogue, trials_v2
from superline.integrations.trials_v2 import screening
from superline.tools import trials
from tests.c3_support import sample_report
from tests.s1_support import DEVICE, PATIENT, call, client, confirm, s1_home
from tests.s89_support import decide, install_upstreams, upload


def test_v2_only_consent_and_match_start(client):
    tid = "NCT06740071"
    assert trials_catalogue.get_legacy(tid) is None
    store = trials_v2.catalogue()
    row = store.get(tid)
    display = "前列腺根治术后盆底肌训练研究"
    store.save_translation(tid, screening.title_key(row), display)
    response = client.get(f"/app/v1/consents/{tid.lower()}", headers=DEVICE)
    assert response.status_code == 200
    consent = response.json()
    assert consent["trial_id"] == tid and consent["title"] == display
    assert display in consent["what_happens"] and "不带名字" in consent["what_happens"]
    args = {"trial_id": tid.lower()}
    waiting = call(client, "trial_match_start", {**args, "request_id": "s15-trial-propose"})
    card = client.get("/app/v1/cards/" + waiting["card"], headers=DEVICE).json()
    assert card["title"] == display
    assert all(card["data"][key] == consent[key] for key in ("trial_id", "title", "what_happens", "duration_min_est"))
    token = confirm(client, tid.lower(), "trial").json()["confirm_token"]
    started = call(client, "trial_match_start", {**args, "confirm_token": token, "request_id": "s15-trial-start"})
    assert started["data"]["status"] == "queued"
    assert started["data"]["duration_min_est"] == consent["duration_min_est"]
    service = trials.adapter().service
    client.portal.call(service.wait_idle)
    job = service.store.get(started["data"]["job_id"])
    assert job["status"] == "done"
    assert job["trial_snapshot"]["registry_eligibility"]["eligibility"] == row["eligibility"]
    store.upsert([{**row, "what_happens": "平台会核对是否适合这项训练研究。", "duration_min_est": 8}])
    updated = client.get(f"/app/v1/consents/{tid}", headers=DEVICE).json()
    assert "平台会核对是否适合这项训练研究。" in updated["what_happens"]
    assert updated["duration_min_est"] == 8


def test_match_cards_keep_registered_text_and_full_reason(client, monkeypatch):
    tid = "NCT06740071"
    row = trials_v2.catalogue().get(tid)
    report = sample_report(tid, "ineligible")
    reason = "手术方式需要按病历核对。" + "该条判定的依据需要完整显示。" * 12
    report["rows"][0]["criteria"] = [
        {"kind": "inclusion", "verdict": "not-satisfied", "reason": reason},
        {"kind": "exclusion", "verdict": "unknown", "text": "第 1 条排除标准", "missingFact": "近期用药"},
        {"kind": "exclusion", "verdict": "not-satisfied", "text": "第 9 条排除标准"},
    ]
    service = trials.adapter().service

    async def finish(ctx):
        return matching.map_report(report, tid, ctx.trial)

    monkeypatch.setattr(service.executor, "execute", finish)
    token = confirm(client, tid, "trial").json()["confirm_token"]
    result = call(client, "trial_match_start", {"trial_id": tid, "confirm_token": token, "request_id": "s15-match-card"})
    assert result["ok"]
    client.portal.call(service.wait_idle)
    inbox = client.get("/app/v1/inbox?wait=0", headers=DEVICE).json()["messages"]
    result = call(client, "trial_match_result", {"trial_id": tid})
    for card_id in (result["card"], next(item["card"] for item in inbox if item["kind"] == "trial")):
        card = client.get("/app/v1/cards/" + card_id, headers=DEVICE).json()["data"]
        assert card["fit_status"] == "ineligible" and "不符合" in card["plain"]
        assert card["open_questions"] == ["临床 T 分期", "近期用药"]
        assert card["match"]["blocks"] == [{"label": "不符合", "reason": reason}]
        criteria = card["match"]["criteria"]
        assert [(item["text"], item["kind"]) for item in criteria] == [
            (row["eligibility"]["inclusion"][0], "入选"), (row["eligibility"]["exclusion"][0], "排除"),
            ("第 9 条排除标准", "排除"),
        ]
        assert criteria[0]["reason"] == reason and reason not in "".join(card["why"])
    trials_v2.catalogue().upsert([{**row, "eligibility": {"inclusion": ["Revised criterion"], "exclusion": []}}])
    historical = client.get("/app/v1/cards/" + result["card"], headers=DEVICE).json()["data"]
    assert historical["match"] is None
    assert historical["match_history"][0]["criteria"][0]["text"] == row["eligibility"]["inclusion"][0]


async def test_trial_translation_shares_call_and_cache(tmp_db):
    store = trials_v2.Store(tmp_db)
    base = {"title_en": "Training after prostatectomy", "relevance_tier": "A",
            "arms": [{"name": "Training", "intervention": "Pelvic floor exercise", "role": "experimental"}],
            "primary_endpoints": ["Pad use"]}
    rows = [{**base, "trial_id": "NCT09999991"},
            {**base, "trial_id": "NCT09999992", "title_zh": "术后训练研究", "relevance_tier": "B"},
            {**base, "trial_id": "NCT09999993", "relevance_tier": "C"}]
    store.upsert(rows)
    calls = []

    def translate(request):
        body = json.loads(request.content)
        fields = json.loads(body["messages"][-1]["content"])
        calls.append(fields)
        response = {"title_zh": "术后训练研究", "arms_zh": [{"name": "训练组", "intervention": "盆底肌训练"}],
                    "primary_endpoints_zh": ["垫片使用量"]}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(response)}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(translate)) as http:
        async def run():
            return await screening.enrich(store, screening.Model(http, "fixture"), tasks=("title",), facts=[])

        assert (await run())["model_calls"] == {"title": 2}
        assert (await run())["model_calls"] == {}
        store.upsert([{**rows[0], "primary_endpoints": ["Pad weight"]}])
        assert (await run())["model_calls"] == {"title": 1}
    assert len(calls) == 3 and all(item["arms"] and item["primary_endpoints"] for item in calls)
    card = trials_v2.make_card(store.get(rows[0]["trial_id"]), store=store)
    assert card["title_zh"] == "术后训练研究"
    assert card["arms_zh"] == [{"name": "训练组", "intervention": "盆底肌训练", "role": "experimental"}]
    assert card["arms"][0]["name"] == "Training"
    assert card["primary_endpoints_zh"] == ["垫片使用量"] and card["primary_endpoints"] == ["Pad weight"]
    assert "arms_zh" not in trials_v2.make_card(store.get(rows[2]["trial_id"]), store=store)
    assert trials_v2.make_card(store.get(rows[0]["trial_id"]), store=store, patient="P000044")["arms_zh"] == card["arms_zh"]


def test_public_frontier_page_keeps_linked_sources(client):
    def item(key, title, *, source="news", summary="研究报告了前列腺癌根治术后患者的盆底训练随访结果。", **metadata):
        return frontier.normalize_item({"id": key, "titleZh": title, "summary": summary,
                                        "publishedAt": clock.real.iso(), "sourceType": source,
                                        "tags": [{"slug": "prostatic-neoplasms"}],
                                        "url": f"https://example.test/{key}", **metadata})

    items = [
        item("news", "DASL-HiCaP：前列腺癌根治术后辅助治疗首批结果", eventId="esmo-101"),
        item("conference", "前列腺癌根治术后辅助治疗结果在 ESMO 报告", source="conference", eventId="esmo-101"),
        item("journal", "DASL-HiCaP：前列腺癌根治术后辅助治疗主要结果", source="journal", eventId="esmo-101"),
        item("near", "DASL-HiCaP 前列腺癌根治术后辅助治疗主要结果公布"),
        item("animal", "前列腺癌根治术后辅助治疗小鼠实验"),
        item("cell", "前列腺癌根治术后辅助治疗报告", evidenceType="in vitro"),
        item("empty", "前列腺癌根治术后辅助治疗登记更新", summary="登记信息未提供。"),
        item("human", "前列腺癌术后尿失禁康复的临床随访", summary="人体研究延续此前小鼠研究的发现，报告了患者的控尿恢复。"),
    ]
    frontier.upsert_items(items)
    link = client.get("/app/v1/page-link", headers=DEVICE, params={"page": "foryou"}).json()["url"]
    news = client.get("/m/api/foryou?all=news&" + urlsplit(link).query).json()["news"]
    tested_ids = {item["item_id"] for item in items}
    public = [article for article in news if article["item_id"] in tested_ids]
    assert {article["item_id"] for article in public} == tested_ids
    assert all(article["personalized"] is False and article["url"] for article in public)


def test_patient_tool_compatibility_timestamp_uses_wall_clock(client, wall_clock):
    wall_clock.set("2026-11-20T16:00:00+08:00")
    stamp = clock.real.iso()
    assert clock.iso() != stamp
    for tool in ("today", "invalid_tool"):
        result = call(client, tool)
        assert result["sim_time"] == result["server_time"] == stamp
        assert db.connect().execute("SELECT sim_time FROM tool_calls ORDER BY id DESC LIMIT 1").fetchone()[0] == stamp
    logged = [json.loads(line) for line in (CONFIG.home / "logs" / "superline.log").read_text().splitlines()]
    assert [entry["sim_time"] for entry in logged if entry["kind"] == "tool_call"] == [stamp, stamp]
    event = bus.publish({"kind": "system.clock", "source": "sim", "actor": {"type": "system", "id": "system"}})
    assert event["sim_time"][:10] == clock.iso()[:10] != stamp[:10]


def test_lab_receipt_counts_source_items_in_system_wording(client, monkeypatch):
    install_upstreams(monkeypatch)
    proposal = upload(client)
    response = decide(client, proposal, request_id="s15-labs-receipt").json()
    assert response["receipt"]["written_items"] == 3 and response["receipt"]["written"] == 4
    assert response["receipt"]["message"] == "记下了 3 项化验结果"
    assert response["status"] == "partial" and response["say"] == "记下了 3 项化验结果，其余的没记。"
    replay = decide(client, proposal, request_id="s15-labs-receipt").json()
    assert replay["status"] == "already_recorded" and replay["receipt"] == response["receipt"]
    assert replay["say"] == "这张单子之前处理过，当时记下了 3 项化验结果。"
