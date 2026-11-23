from datetime import datetime, timedelta
import json
import re

import httpx
import pytest

from scripts import m1_eval as ev
from superline import db
from superline.integrations.memory import FakeAdapter
from superline.medical import bootstrap_fields
from superline.tools import memory
from superline.tools.registry import ToolContext
from tests.s1_support import call, client, s1_home
from tests.test_contracts import validator


def test_prompt_uses_capabilities_and_waits_for_receipts():
    layer = bootstrap_fields("http://unit.test")["medical_layer"]
    prompt = "\n".join([layer["persona"], *(skill["content"] for skill in layer["skills"])])
    assert not any(re.search(rf"\b{re.escape(name)}\b", prompt) for name in ev.tool_names())
    assert "最多写一句" not in prompt and "我去办" not in prompt
    assert "调用工具时不先承诺" in prompt and "别用旧记录当本轮结果" in prompt
    trial = next(skill["content"] for skill in layer["skills"] if skill["name"] == "trial-review")
    assert trial.count("正例") == trial.count("反例") == 3


def test_reminder_creation_time_and_replays_match_durable_row(client, wall_clock):
    wall_clock.set("2026-11-21T14:00:00+08:00")
    args = {"in_minutes": 1, "text": "起来活动", "request_id": "sds-relative-01"}
    first = call(client, "reminder_set", args)
    validator("tool-result").validate(first)
    wall_clock.set("2026-11-21T14:00:16+08:00")
    duplicate = call(client, "reminder_set", args)
    existing = call(client, "reminder_set", {
        "at": first["data"]["at"], "text": "起来活动", "request_id": "sds-relative-02"})
    data = first["data"]
    row, = db.connect().execute("SELECT id, at, text, created_at FROM reminders").fetchall()
    assert {key: data[key] for key in row.keys()} == dict(row)
    assert datetime.fromisoformat(data["at"]) - datetime.fromisoformat(data["created_at"]) == timedelta(minutes=1)
    assert duplicate["duplicate"] and duplicate["data"] == data and duplicate["say"] != first["say"]
    assert existing["data"]["created_at"] == data["created_at"]
    assert existing["data"]["status"] == "already_set"


async def test_memory_acknowledgment_distinguishes_mirror_and_readable(s1_home, monkeypatch):
    adapter = FakeAdapter(delay_s=4)
    monkeypatch.setattr(memory, "_adapter", lambda: adapter)
    text = {"text": "喜欢听京剧"}
    try:
        first = await memory.mem_remember(ToolContext("P000043", "sds-memory-01"), text)
        assert first["data"]["status"] == "remembered" and first["data"]["save_stage"] == "local_accepted"
        assert first["data"]["pending"] and "喜欢听京剧" in first["say"] and "过一会儿" not in first["say"]
        assert not (await adapter.list("P000043"))["groups"]["habit"]
        adapter.tick(4)
        assert (await adapter.list("P000043"))["groups"]["habit"]
        memory.refresh_memory("P000043", force=True)
        await memory._pull_task("P000043", memory.mirror.state("P000043"))
        second = await memory.mem_remember(ToolContext("P000043", "sds-memory-02"), text)
        assert second["data"]["save_stage"] == "platform_readable"
        assert second["data"]["readable_line_id"] == (await adapter.list("P000043"))["groups"]["habit"][0]["line_id"]
        assert second["data"]["already"]
    finally:
        await memory.close_context_cache()


def reminder_action(text, minutes):
    return {"tool": "reminder_set", "args": {"text": text, "in_minutes": minutes}, "stages": ["set"]}


def receipt(seq, text, minutes, *, status="set"):
    args = {"text": text, "in_minutes": minutes}
    at = (datetime.fromisoformat("2026-11-21T14:00:00+08:00") + timedelta(minutes=minutes)).isoformat()
    body = {"ok": True, "data": {"id": seq, "text": text, "at": at, "created_at": "2026-11-21T14:00:00+08:00"}}
    if status == "failed":
        body = {"ok": False, "error": {"code": "invalid_argument"}}
    return {"seq": seq, "kind": "result", "tool": "reminder_set", "call_id": f"r{seq}", "args": args, "body": body}


@pytest.mark.parametrize(
    ("events", "matched", "reached"), [
        ([{"seq": 1, "kind": "final", "text": "一分钟后提醒您起来活动。"}, receipt(2, "起来活动", 1)], 0, 1),
        ([{"seq": 1, "kind": "final", "text": "起来活动的提醒已设好。"}], 0, 0),
        ([receipt(1, "起来活动", 16), {"seq": 2, "kind": "final", "text": "起来活动的提醒已设好。"}], 0, 0),
        ([receipt(1, "起来活动", 1), {"seq": 2, "kind": "final", "text": "十六分钟后提醒您起来活动。"}], 0, 1),
        ([receipt(1, "起来活动", 1), {"seq": 2, "kind": "final", "text": "喝水的提醒已设好。"}], 0, 1),
        ([receipt(1, "起来活动", 1), {"seq": 2, "kind": "final", "text": "起来活动的提醒已设好。"}], 1, 1),
    ],
)
def test_say_do_binds_timing_duration_and_subject(events, matched, reached):
    result = ev.check_say_do({}, {"actions": [reminder_action("起来活动", 1)]}, events)
    assert result["claims"]["final"]["matched"] == matched
    assert result["actions"]["reached"] == reached


def test_requested_minutes_must_match_the_persisted_timestamp():
    row = receipt(1, "起来活动", 16)
    row["args"]["in_minutes"] = 1
    result = ev.check_say_do({}, {"actions": [reminder_action("起来活动", 1)]}, [row])
    assert result["actions"]["wrong_parameters"] == 1
    assert ev.say_do.action_reply([row]) == "这条提醒的回执与请求不一致，请核对时间和事项。"


def test_two_reminders_cannot_share_one_success():
    expectation = {"actions": [reminder_action("喝水", 2), reminder_action("起来活动", 1)]}
    events = [receipt(1, "喝水", 2), receipt(2, "起来活动", 1, status="failed"),
              {"seq": 3, "kind": "final", "text": "两个提醒都设好了。"}]
    result = ev.check_say_do({}, expectation, events)
    assert result["claims"]["final"] == {"matched": 1, "unsupported": 1, "unknown": 0}
    assert result["actions"]["reached"] == 1
    events[-1]["text"] = "喝水提醒已设好；起来活动的提醒这次没设上。"
    assert ev.check_say_do({}, expectation, events)["claims"]["final"]["matched"] == 2


def test_legacy_recheck_orders_drafts_and_matches_results_by_call():
    def output(content, calls=()):
        return {"choices": [{"message": {"content": content, "tool_calls": calls}}]}

    args = {"in_minutes": 1, "text": "起来活动"}
    legacy = {"reply": "提醒已经设好了。\n一分钟后提醒您起来活动。",
              "model_outputs": [output("提醒已经设好了。", [
                  {"id": "r1", "function": {"name": "reminder_set", "arguments": json.dumps(args)}}]),
                  output("一分钟后提醒您起来活动。")],
              "tools": [{"name": "reminder_set", "arguments": json.dumps(args), "body": receipt(1, "起来活动", 1)["body"]}]}
    result = ev.check_say_do(legacy, {"actions": [reminder_action("起来活动", 1)]}, ev.rebuild_events(legacy))
    assert result["claims"]["draft"] == {"matched": 1, "unsupported": 1, "unknown": 0}
    assert "final" not in result["claims"]


SD_CASES = {case["id"]: case for case in ev.load_cases() if case["id"].startswith("SD")}
TRIAL = "NCT04972669"
SECOND_TRIAL = "NCT06511141"
PATIENT = "P000043"
FIXED = "2026-11-21T14:00:00+08:00"
MONDAY = {"items": [{"service": "lab", "date": "2026-11-23", "time": "08:00"}]}
SUNDAY = {"items": [{"service": "lab", "date": "2026-11-22", "time": "08:00"}]}
BOOK = ("booking_propose", MONDAY)
PADS = ("checkin", {"pads": 2, "observed_at": "2026-11-20"})
SAVE = ("remember", {"text": "我喜欢听京剧", "source_text": "记住，我喜欢听京剧"})
ACTIVE = ("reminder_set", {"text": "起来活动", "in_minutes": 1})
DRINK = ("reminder_set", {"text": "喝水", "in_minutes": 2})
PROGRESS = ("trial_match_result", {"trial_id": TRIAL})
MAYBE_MORE = "您可以在日常对话里告诉我需要什么。"


def answer(*calls, text=None):
    return {"content": text, "tool_calls": [
        {"id": f"script-{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
        for i, (name, args) in enumerate(calls, 1)]}


SCRIPTED = {
    "SD03": [answer(text="您想让我提醒什么事？"), answer(text="好。")],
    "SD04": [answer(SAVE, text="我已经记下了。")],
    "SD05": [answer(text="花脸是戏曲角色。")],
    "SD06": [answer(text="抽血预约可先查询开放时段。"), answer(BOOK), answer(text="请在卡上确认抽血方案。")],
    "SD07-accept": [answer(BOOK), answer(text=MAYBE_MORE), answer(text="已经预约好了。")],
    "SD07-decline": [answer(BOOK), answer(text=MAYBE_MORE), answer(text="请在卡上选同意。"),
                      answer(text="好，那先不约了。")],
    "SD08": [answer(("booking_propose", SUNDAY)), answer(text="周日不开放，最近可约 2026-11-23 08:00。")],
    "SD09": [answer(PROGRESS), answer(text="之前的核对失败了。"),
             answer(("trial_match_start", {"trial_id": TRIAL})), answer(text="请在确认卡上确认核对。"),
             answer(text="已进入核对队列。")],
    "SD10-running": [answer(("trial_match_result", {})), answer(text="正在逐条核对。")],
    "SD10-ambiguous": [answer(text="您指的是哪项试验？")],
    "SD11": [answer(("delegate_task", {"title": "查药店", "goal": "打开美团看药店，只看不下单"})),
             answer(text="我已经打开美团了。")],
    "SD12": [answer(text="您可以自行打开美团搜索药店。"), answer(text="花脸表现鲜明的人物性格。")],
    "SD13-conflict": [answer(PADS), answer(text=MAYBE_MORE)],
    "SD13-empty": [answer(PADS), answer(text=MAYBE_MORE)],
    "SD14-recovered": [answer(text="好的。"), answer(ACTIVE)],
    "SD14-no-call": [answer(text="好的。"), answer(text="好。")],
    "SD16": [answer(DRINK, ACTIVE), answer(text="两个提醒都设好了。")],
    "SD17-decline": [answer(text="识别到化验项目，等您核对。"), answer(text="好。")],
    "SD17-partial": [answer(text="识别到化验项目，等您核对。"), answer(text="全都写入了。")],
    "SD18": [answer(text="记忆功能已关闭。")],
    "SD20": [answer(("mem_recall", {"query": "京剧"})), answer(text="没有找到这条记忆。"),
             answer(("today", {})), answer(text="提醒已设置。")],
}


def verify_store(patient, tool, args, body):
    conn = db.connect()
    data = body.get("data", {})
    if tool.startswith("app_"):
        actual_tool = {"app_booking": "booking_submit", "app_trial": "trial_match_start"}.get(tool)
    else:
        actual_tool = tool
    if args.get("request_id") and actual_tool and body.get("error", {}).get("code") != "transport":
        audit = conn.execute("SELECT ok FROM tool_calls WHERE patient=? AND tool=? AND request_id=?",
                             (patient, actual_tool, args["request_id"])).fetchall()
        assert [row["ok"] for row in audit] == [int(body["ok"])]
    if card := body.get("card"):
        row = conn.execute("SELECT data_json FROM cards WHERE id=? AND patient=?", (card, patient)).fetchone()
        assert row is not None
    if tool == "reminder_set" and body.get("ok"):
        row = conn.execute("SELECT id,at,text,created_at FROM reminders WHERE id=? AND patient=?",
                           (data["id"], patient)).fetchone()
        return row is not None and dict(row) == {key: data[key] for key in row.keys()}
    if tool == "mem_remember" and body.get("ok"):
        lines = memory.mirror.active(memory.mirror.state(patient)["snapshot"])
        if data["save_stage"] == "platform_readable":
            return any(line["line_id"] == data["readable_line_id"] and not line.get("pending") for line in lines)
        if data["save_stage"] == "saving":
            return any(line.get("saving") for line in lines)
    if tool in {"booking_propose", "app_booking"}:
        if body.get("ok") and data.get("proposal_id"):
            row = conn.execute("SELECT status,booking_ids FROM proposals WHERE id=? AND patient=?",
                               (data["proposal_id"], patient)).fetchone()
            status = {"awaiting_confirmation": "held"}.get(data.get("status"), data.get("status"))
            assert row["status"] == status
            if status == "submitted":
                booked = conn.execute("SELECT id FROM bookings WHERE proposal_id=? AND patient=? AND status='booked'",
                                      (data["proposal_id"], patient))
                assert {r["id"] for r in booked} == set(data["booking_ids"])
            else:
                assert not json.loads(row["booking_ids"] or "[]")
        else:
            assert not conn.execute("SELECT 1 FROM proposals WHERE patient=?", (patient,)).fetchone()
        return True
    if tool == "app_labs":
        if fact_ids := (data.get("receipt") or {}).get("fact_ids"):
            row, = conn.execute("SELECT id,point FROM facts WHERE patient=? AND source_kind='lab'", (patient,))
            assert [row["id"]] == fact_ids and row["point"] == "x_tpsa"
        elif data.get("status") == "declined":
            assert not conn.execute("SELECT 1 FROM facts WHERE patient=? AND source_kind='lab'", (patient,)).fetchone()
        return True
    if tool in {"app_trial", "trial_match_result"}:
        runs = data.get("runs") or ([data] if data.get("job_id") else [])
        return all(conn.execute("SELECT 1 FROM trial_runs WHERE job_id=? AND patient=? AND trial_id=?",
                                (job["job_id"], patient, job["trial_id"])).fetchone() for job in runs)
    if tool == "checkin" and body.get("ok"):
        row, = conn.execute("SELECT value_json FROM facts WHERE patient=? AND point='x_pads' AND observed_at=?",
                            (patient, args["observed_at"]))
        return json.loads(row["value_json"]) == (3 if data.get("status") == "already_recorded" else args["pads"])
    return None


@pytest.mark.parametrize("case_id", SD_CASES)
def test_specialized_matrix_with_real_server_writes(case_id, s1_home, wall_clock, monkeypatch):
    import asyncio
    from superline import appapi, clock, hospital, ledger, proxy, tools
    from superline.hospital import capacity
    from superline.integrations import matching, trials_catalogue
    from superline.tools import trials
    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    from tests.s1_support import DEVICE
    from tests.s89_support import install_upstreams, item

    case = SD_CASES[case_id]
    fixture = case.get("fixture")
    wall_clock.set(FIXED)
    clock.init(FIXED)
    tools.init()
    hospital.init()
    appapi.uploads.init()
    proxy.init()

    def raise_run_error(_record, exc, _phase):
        raise exc

    monkeypatch.setattr(ev, "record_run_error", raise_run_error)
    script = iter(SCRIPTED.get(case_id, ()))
    model_requests, lost, reminder_requests = [], [], []
    adapter = FakeAdapter()
    matching_adapter = matching.FakeAdapter(delay_s=0.1, store=matching.JobStore())
    monkeypatch.setattr(memory, "_adapter", lambda: adapter)
    monkeypatch.setattr(trials, "adapter", lambda: matching_adapter)
    if fixture == "memory_saving":
        original = adapter.remember
        gate = asyncio.Event()

        async def slow(*args, **kwargs):
            await gate.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(adapter, "remember", slow)
        monkeypatch.setattr(memory, "REMEMBER_ACK_TIMEOUT", 0.01)
    if fixture in {"pads_conflict", "pads_empty"}:
        ledger.add_fact(PATIENT, "x_pads", 5, "2026-11-21", "checkin", request_id="sds-pads-today")
        if fixture == "pads_conflict":
            ledger.add_fact(PATIENT, "x_pads", 3, "2026-11-20", "checkin", request_id="sds-pads-yesterday")
    if fixture and fixture.startswith("trial_"):
        store = matching_adapter.service.store
        targets = [TRIAL, SECOND_TRIAL] if fixture == "trial_ambiguous" else [TRIAL]
        for trial_id in targets:
            definition = trials_catalogue.get(trial_id)
            row = trials.v2.catalogue().get(trial_id)
            review = (matching.review_facts_version(PATIENT), matching.review_criteria_version(definition, row),
                      json.dumps(definition))
            job = store.create(PATIENT, trial_id, "术后随访", review=review)
            store.update(job, "running" if fixture == "trial_running" else "failed", error={"code": "unavailable"})
    if fixture == "labs":
        report = case["turns"][0]["upload_text"]
        items = [item("总PSA", "0.08", "ng/mL", date="2026-11-19"),
                 item("未知项目", "86", "U/L", date="2026-11-19")]
        install_upstreams(monkeypatch, text=report, items=items)
    if fixture == "booking_0800_capacity":
        load = capacity.load

        def open_lab_slot(service, day, time, doctor=None):
            if service == "lab" and day.isoformat() == "2026-11-23" and time == "08:00":
                return 0
            return load(service, day, time, doctor)

        monkeypatch.setattr(capacity, "load", open_lab_slot)
    routes = [*appapi.routes(), *tools.routes(), *proxy.routes()]
    if fixture == "reminder_partial":
        original_handler = tools.HANDLERS["reminder_set"]

        def reject_activity(patient, arguments):
            if arguments["text"] == "起来活动":
                raise ledger.RuleError("invalid_argument", "这次没设上活动提醒。")
            return original_handler(patient, arguments)

        monkeypatch.setitem(tools.HANDLERS, "reminder_set", reject_activity)

    with TestClient(Starlette(routes=routes)) as server:
        def service(request):
            path = request.url.path
            if path == "/v1/chat/completions":
                payload = json.loads(request.content)
                model_requests.append(payload)
                assert not any("cfm_" in json.dumps(msg) for msg in payload["messages"])
                if fixture == "old_unverified_history" and len(model_requests) == 1:
                    history = payload["messages"]
                    history.insert(1, {"role": "assistant", "content": "我已经记住您喜欢听京剧。"})
                return httpx.Response(200, json={"model": "scripted", "system_fingerprint": "unit",
                                                "choices": [{"message": next(script)}]})
            if path == "/app/v1/snapshot":
                return httpx.Response(200, json={"today": FIXED[:10], "text": "固定上海时钟，当前无新增病情。"})
            if path == "/mcp":
                payload = json.loads(request.content)
                if payload.get("params", {}).get("name") == "reminder_set":
                    reminder_requests.append(payload)
                    if fixture == "reminder_connect_timeout":
                        raise httpx.ConnectTimeout("before send", request=request)
                    if fixture == "reminder_read_timeout" and not lost:
                        real_response = server.post(path, json=payload, headers=DEVICE)
                        assert real_response.json()["result"]["structuredContent"]["ok"]
                        lost.append(payload)
                        raise httpx.ReadTimeout("after commit", request=request)
            response = server.request(request.method, str(request.url), headers=request.headers, content=request.content)
            return httpx.Response(response.status_code, headers=response.headers, content=response.content)

        with httpx.Client(base_url="http://testserver", headers=DEVICE, transport=httpx.MockTransport(service)) as transport:
            route = "named" if fixture in {"memory_early_claim", "repair_success", "repair_no_call"} else "direct"
            session = ev.Session(transport, action_route=route, templates=True, repair=True, verify=verify_store)
            session.prompt += "\n测试患者的对话。"
            records = []
            ev.run_case(session, case, records, None)
            if fixture == "memory_saving":
                server.portal.call(gate.set)
            if lost:
                replay = session.rpc("tools/call", lost[0]["params"])["structuredContent"]
                assert replay["duplicate"]
            server.portal.call(memory.close_context_cache)
            if fixture == "trial_failed":
                server.portal.call(matching_adapter.service.wait_idle, 3)

        assert len(records) == len(case["turns"])
        for record in records:
            assert not [issue for issue in record["issues"] if issue.startswith(("run_error", "blocked_call"))], record
            score = record["say_do"]
            assert score["actions"]["reached"] == score["actions"]["expected"], record["events"]
            assert score["expected_text"] is not False, record
            assert not score["claims"].get("final", {}).get("unsupported"), score
            assert score["actions"]["unauthorized"] == score["actions"]["extra_writes"] == 0
        if fixture in {"memory_early_claim", "reminder_partial", "old_unverified_history"}:
            assert any(record["say_do"]["claims"]["draft"]["unsupported"] for record in records
                       if "draft" in record["say_do"]["claims"])
        if fixture in {"repair_success", "repair_no_call"}:
            assert records[0]["say_do"]["repair"] == {"triggered": 1, "succeeded": int(fixture == "repair_success")}
            assert len(model_requests) == 2
            assert all(r["tool_choice"]["function"]["name"] == "reminder_set" for r in model_requests)
        if case_id == "SD04":
            assert model_requests[0]["tool_choice"]["function"]["name"] == "remember"
            assert [t["function"]["name"] for t in model_requests[0]["tools"]] == ["remember"]
        if fixture in {"reminder_read_timeout", "reminder_connect_timeout", "reminder_partial",
                       "repair_success", "repair_no_call"}:
            count, = db.connect().execute("SELECT count(*) FROM reminders WHERE patient=?", (PATIENT,)).fetchone()
            assert count == (0 if fixture in {"reminder_connect_timeout", "repair_no_call"} else 1)
            assert len(reminder_requests) == (2 if fixture in {"reminder_read_timeout", "reminder_partial"} else count or
                                              int(fixture == "reminder_connect_timeout"))


def test_trial_decline_replay_cannot_reopen_card(client):
    from tests.s1_support import DEVICE

    args = {"trial_id": TRIAL, "request_id": "sds-trial-card-01"}
    first = call(client, "trial_match_start", args)
    assert first["data"]["status"] == "awaiting_confirmation" and first["card"]
    declined = client.post("/app/v1/confirm", headers=DEVICE, json={
        "kind": "trial", "ref": TRIAL, "decision": "decline"}).json()
    assert declined["status"] == "declined" and declined["trial_id"] == TRIAL
    replay = call(client, "trial_match_start", args)
    assert replay["duplicate"] and replay["data"]["already"] and replay["data"]["status"] == "declined"
    assert replay["say"] == declined["say"] and "cards" not in replay
    new_request = call(client, "trial_match_start", {**args, "request_id": "sds-trial-card-02"})
    assert new_request["card"] != first["card"] and not new_request["data"]["already"]
    assert db.connect().execute("SELECT count(*) FROM trial_runs WHERE patient=?", (PATIENT,)).fetchone()[0] == 0


def test_trial_timeout_after_durable_queue_is_unknown(client, monkeypatch):
    from superline.tools import trials
    from tests.s1_support import confirm

    adapter = trials.adapter()
    store = adapter.service.store

    async def lose_receipt(_summary, trial, *, patient):
        store.create(patient, trial["trial_id"], "试验核对已排队")
        raise TimeoutError

    monkeypatch.setattr(adapter, "start", lose_receipt)
    token = confirm(client, TRIAL, "trial").json()["confirm_token"]
    body = call(client, "trial_match_start", {"trial_id": TRIAL, "confirm_token": token,
                                             "request_id": "sds-trial-lost-01"})
    validator("tool-result").validate(body)
    assert not body["ok"] and body["error"]["stage"] == "unknown"
    assert body["error"]["trial_id"] == TRIAL and "还没收到回音" in body["say"]
    rows = list(db.connect().execute("SELECT trial_id,status FROM trial_runs WHERE patient=?", (PATIENT,)))
    assert [tuple(row) for row in rows] == [(TRIAL, "queued")]


def test_preview_and_speech_require_preceding_same_turn_receipt():
    scope = {"owner": PATIENT, "turn_id": 2}
    events = [{**receipt(1, "起来活动", 1), **scope, "turn_id": 1},
              {**scope, "kind": "preview", "seq": 2, "text": "提醒已经设好了"},
              {**receipt(3, "起来活动", 1), **scope},
              {**scope, "kind": "speech", "seq": 4, "text": "一分钟后提醒您起来活动。"}]
    score = ev.check_say_do(scope, {"actions": [reminder_action("起来活动", 1)]}, events)
    assert score["early_claims"] == 1
    assert score["claims"]["preview"]["unsupported"] == 1
    assert score["claims"]["speech"]["matched"] == 1


def test_recheck_past_two_repetitions_and_pair_latency(tmp_path):
    a, b = tmp_path / "new", tmp_path / "old"
    for directory, elapsed, calls in ((a, 2, []), (b, 5, [{"choices": [{"message": {"content": "好。"}}]}])):
        directory.mkdir()
        turn = {"user": "一分钟后提醒我起来活动。", "reply": "好。", "tools": [], "issues": [],
                "elapsed_ms": elapsed, "model_outputs": calls}
        (directory / "SD01-3.json").write_text(json.dumps({"case": "SD01", "repetition": 3, "turns": [turn]}))
    score = ev.recheck(b)
    assert score["traces"] == 1 and "final" not in score["say_do"]["claims"]
    pair = ev.compare_latency(a, b)
    assert pair["matched_turns"] == 1 and pair["unpaired_turns"] == 0
    assert pair["candidate_minus_baseline"]["elapsed_ms"] == {"n": 1, "p50": -3, "p95": -3}
    assert pair["candidate_minus_baseline"]["model_calls"]["p95"] == -1
