import asyncio
import json
from time import monotonic, sleep

import httpx
from starlette.testclient import TestClient

from superline import db
from superline.app import create_app
from superline.integrations import matching, trials_v2
from superline.tools import trials
from tests.s1_support import DEVICE, OPERATOR, PATIENT, call, client, confirm, s1_home
from tests.s56_clock_memory_test import MemoryPlatform, await_stats, get_page, post_turn


TRIAL = "NCT04972669"


def test_slow_memory_sync_keeps_local_reads_and_eventually_counts_readback(s1_home, monkeypatch):
    platform = MemoryPlatform(monkeypatch)
    delay_reads = False

    async def handle(request):
        path = request.url.path.removeprefix(platform.adapter.BASE_PATH)
        if path == "/records" and delay_reads:
            await asyncio.sleep(12)
        response = await platform.handle(request)
        if path.endswith("/confirm") and response.is_success:
            candidate = path.split("/")[2]
            text = platform.candidates[candidate][0]["text"]
            platform.records[candidate] = {"id": "linked-record", "value": text, "kind": "preference",
                                           "status": "active"}
            body = response.json()
            body["data"]["admission"].update(state="completed", recordIds=["linked-record"])
            return httpx.Response(200, json=body)
        return response

    monkeypatch.setattr(platform.adapter, "_transport", httpx.MockTransport(handle))
    with TestClient(create_app()) as app:
        app.get("/app/v1/bootstrap", headers=DEVICE)
        remembered = call(app, "mem_remember", {"request_id": "sdt-remember-01", "text": "喜欢听京剧", "category": "habit"})
        assert remembered["ok"]
        delay_reads = True
        assert post_turn(app, text="我喜欢早上散步").status_code == 202
        await_stats(app, platform_confirmed=1, readable=0)
        assert get_page(app, "memory")["syncing"]
        started = monotonic()
        recall = call(app, "mem_recall", {"query": "京剧"})
        opened = call(app, "mem_open")
        assert recall["data"]["items"][0]["text"] == "喜欢听京剧"
        assert "喜欢听京剧" in opened["data"]["habits"]
        assert all(result["data"]["source"] == "local" and "本机" not in result.get("say", "")
                   for result in (recall, opened))
        sleep(max(0, 9 - (monotonic() - started)))
        pending = app.get("/m/api/memory?poll=1").json()
        assert pending["syncing"] and "error" not in pending
        assert app.get("/api/v1/memory/stats", headers=OPERATOR).json()["readable"] == 0
        await_stats(app, platform_confirmed=1, readable=1)
        deadline = monotonic() + 3
        while (settled := app.get("/m/api/memory?poll=1").json())["syncing"]:
            assert monotonic() < deadline
            sleep(.02)
        assert "error" not in settled
        assert any(line["text"] == "我喜欢早上散步" for line in settled["groups"]["habit"])
        for result in (call(app, "mem_recall", {"query": "京剧"}), call(app, "mem_open")):
            assert result["data"]["source"] == "cloud_verified" and "云端" not in result.get("say", "")


def test_trial_current_receipt_and_forced_rerun_over_mcp(client):
    args = {"trial_id": TRIAL}
    store = trials.adapter().service.store

    def approve(request_id, **extra):
        token = confirm(client, TRIAL, "trial").json()["confirm_token"]
        payload = {**args, "request_id": request_id, "confirm_token": token, **extra}
        result = call(client, "trial_match_start", payload)
        client.portal.call(trials.adapter().service.wait_idle, 5)
        return payload, result

    _, first = approve("sdt-trial-001")
    old = store.get(first["data"]["job_id"])
    lookup = {**args, "request_id": "sdt-trial-002", "force": False}
    current = call(client, "trial_match_start", lookup)
    assert current["data"]["status"] == "already_current"
    assert current["data"]["job_id"] == old["job_id"]
    assert current["data"]["finished_at"] == old["finished_at"]
    assert current["data"]["verdict"] and current["data"]["counts"]
    card = client.get(f"/app/v1/cards/{current['card']}", headers=DEVICE).json()
    assert card["type"] == "push.trial" and card["data"]["match"]["job_id"] == old["job_id"]
    replay = call(client, "trial_match_start", lookup)
    assert replay["duplicate"] and replay["say"] == current["say"] and replay["card"] == current["card"]
    assert call(client, "trial_match_start", {**args, "request_id": "sdt-trial-default"})["data"] == current["data"]

    forced = call(client, "trial_match_start", {**args, "request_id": "sdt-trial-003", "force": True})
    assert forced["data"]["status"] == "awaiting_confirmation"
    consent_card = client.get(f"/app/v1/cards/{forced['card']}", headers=DEVICE).json()
    assert consent_card["type"] == "confirm.trial" and consent_card["data"]["force"] is True
    assert len(store.for_patient(PATIENT, TRIAL)) == 1

    payload, rerun = approve("sdt-trial-004", force=True)
    assert rerun["data"]["status"] in ("queued", "running")
    new = store.get(rerun["data"]["job_id"])
    assert new["job_id"] != old["job_id"]
    for field in ("facts_version", "criteria_version", "trial_snapshot"):
        assert new[field] and new[field] == old[field]
    assert call(client, "trial_match_start", payload)["duplicate"]
    assert len(store.for_patient(PATIENT, TRIAL)) == 2


def test_trial_report_and_legacy_cards_hide_criterion_references(client, monkeypatch):
    trial_id = "NCT09001234"
    trials_v2.catalogue().upsert([{
        "trial_id": trial_id, "title_zh": "前列腺癌术后研究",
        "eligibility": {"inclusion": ["已经完成手术"]}, "sources": ["ctgov_api_v2"],
    }])
    service = trials.adapter().service

    class Executor:
        async def execute(self, ctx):
            return matching.map_report({"rows": [{
                "trialId": trial_id, "clinicalEligibility": "ineligible", "criteria": [
                    {"criterionId": "criterion:1", "kind": "inclusion", "verdict": "satisfied",
                     "text": "criterion:1"},
                    {"criterionId": "criterion:2", "kind": "inclusion", "verdict": "not-satisfied",
                     "text": "criterion:2", "reason": "criterion:2 需要核对，见 e:1.2"},
                    {"criterionId": "criterion:3", "kind": "exclusion", "verdict": "unknown",
                     "text": {"text": "criterion:3"}, "missingFact": "criterion:3 的检查结果"},
                ],
            }], "openQuestions": [{"fact": "criterion:3 的检查结果"}]}, trial_id, ctx.trial)

    monkeypatch.setattr(service, "executor", Executor())
    token = confirm(client, trial_id, "trial").json()["confirm_token"]
    start = call(client, "trial_match_start", {"trial_id": trial_id, "confirm_token": token,
                                              "request_id": "sdt-criterion"})
    client.portal.call(service.wait_idle, 5)
    job = service.store.get(start["data"]["job_id"])
    assert job["result"]["criteria"][0]["text"] == "已经完成手术"
    assert job["result"]["criteria"][1]["text"] == "第 2 条入选标准"
    assert job["result"]["criteria"][2]["text"] == "第 3 条排除标准"

    inbox = client.get("/app/v1/inbox?wait=0", headers=DEVICE).json()["messages"]
    notify = next(message for message in inbox if message["kind"] == "trial")
    result = call(client, "trial_match_result", {"trial_id": trial_id})
    get_page(client, "foryou")
    page = client.get("/m/api/foryou", params={"trial_id": trial_id}).json()["trial"]
    for value in (notify, result, page, *(client.get(f"/app/v1/cards/{card}", headers=DEVICE).json()
                                          for card in (result["card"], notify["card"]))):
        serialized = json.dumps(value, ensure_ascii=False)
        assert "criterion:" not in serialized and "e:1.2" not in serialized
    assert "第 2 条入选标准" in result["say"]

    # The same leak is possible in previously persisted reports and in cards whose run is gone.
    old_result = job["result"]
    old_result["criteria"][1].update(text="criterion:2", evidence="criterion:2，见 e:1.2")
    service.store.update(job["job_id"], result=old_result)
    legacy = client.get(f"/app/v1/cards/{notify['card']}", headers=DEVICE).json()
    assert "criterion:" not in json.dumps(legacy, ensure_ascii=False)
    card_data = legacy["data"]
    card_data["match"]["criteria"][0]["text"] = "criterion:2"
    from superline.appapi import cards

    orphan = cards.create(PATIENT, "push.trial", card_data["title"], card_data)
    db.connect().execute("DELETE FROM trial_runs WHERE job_id=?", (job["job_id"],))
    loaded = client.get(f"/app/v1/cards/{orphan}", headers=DEVICE).json()
    assert "criterion:" not in json.dumps(loaded, ensure_ascii=False)
