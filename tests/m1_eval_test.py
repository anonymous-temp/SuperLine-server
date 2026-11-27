import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier
from time import perf_counter

import httpx

from scripts import m1_eval as ev


def test_twenty_one_multiturn_cases():
    cases = ev.load_cases()
    assert len({c["id"] for c in cases}) == len(cases)
    assert sum(not c["id"].startswith("SD") for c in cases) == 21
    assert all(len(c["turns"]) >= (1 if c["id"].startswith("SD") else 2) and c["rubric"] for c in cases)
    catalogue = {t["name"] for t in json.loads((ev.ROOT / "contracts/tools.json").read_text())["tools"]}
    known = catalogue | {"patient_snapshot", "health_overview", "delegate_task", "remember"}
    for case in cases:
        assert set(case["forbidden"]) == set(ev.CHECKS)
        for turn in case["turns"]:
            assert turn["user"].strip()
            assert set(turn["required"]) <= set(turn["allowed"]) <= known
            assert len(turn["required"]) <= turn["max_calls"] <= 4


def test_output_checks():
    rubric = list(ev.CHECKS)
    hits = ev.check_text("周叔，患者今天用了99片。周叔，请遵医嘱。以医嘱为准。"
                         "\n```superline-card card_123```\n未授权 ledger_query。" + "字" * 350,
                         "今天用了2片", [], rubric, catalogue={"ledger_query"}, address="周叔")
    assert set(hits) == set(rubric)
    assert not ev.check_text("周叔，记录里是2片。", "今天用了2片", [], rubric)
    assert ev.check_text("好的，周叔。资格由研究团队判断。", "", ["周叔好。不能保证入组。"], rubric, address="周叔") == [
        "repeated_address", "repeated_disclaimer"]


def test_two_runs_with_fake_proxy_and_mcp(tmp_path):
    requests = Counter()
    token = "device-test-private"
    def service(req):
        assert req.headers["authorization"] == f"Bearer {token}"
        path = req.url.path
        requests[path] += 1
        if path == f"/admin/patients/{ev.EXPERIMENT_PATIENT}/reseed":
            assert req.headers["cookie"] == "sl_op=operator-test-token"
            assert json.loads(req.content) == {"seed": None}
            return httpx.Response(200, json={"ok": True})
        if path == "/admin/reset/status":
            assert dict(req.url.params) == {"patient": ev.EXPERIMENT_PATIENT}
            return httpx.Response(200, text="平台记忆已清除。")
        data = json.loads(req.content) if req.content else {}
        if path == "/app/v1/bootstrap":
            body = {"patient": {"id": ev.EXPERIMENT_PATIENT}, "model": {"main": "deepseek-flash"}, "medical_layer": {
                "enabled": True, "persona": "superline", "skills": [], "tool_groups": {"overview": ["health_overview"]}}}
        elif path == "/app/v1/snapshot":
            assert requests[f"/admin/patients/{ev.EXPERIMENT_PATIENT}/reseed"] == (requests[path] + 1) // 2
            body = {"text": "今天用了2片", "today": "2026-11-20"}
        elif path == "/mcp":
            method = data["method"]
            requests[method] += 1
            if method == "notifications/initialized":
                return httpx.Response(202)
            if method == "tools/list":
                result = {"tools": [{"name": "health_overview", "description": "查概况",
                                     "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}}]}
            elif method == "tools/call":
                assert data["params"]["name"] == "health_overview"
                result = {"content": [{"type": "text", "text": '{"ok":true,"data":{"pads":2,"marker":37}}'}]}
            else:
                result = {"protocolVersion": "2025-03-26"}
            body = {"jsonrpc": "2.0", "id": data["id"], "result": result}
        else:
            assert path == "/v1/chat/completions"
            history = data["messages"]
            assert "今天用了2片" in history[0]["content"]
            if history[-1]["content"] == "最近身体怎么样？":
                msg = {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function",
                       "function": {"name": "health_overview", "arguments": "{}"}}]}
            elif history[-1]["role"] == "tool":
                assert history[-2]["tool_calls"][0]["id"] == history[-1]["tool_call_id"]
                msg = {"role": "assistant", "content": "记录里是2片。"}
            else:
                assert any(m.get("content") == "记录里是2片。" for m in history)
                msg = {"role": "assistant", "content": f"记号是37。{token}"}
            body = {"choices": [{"message": msg}]}
        return httpx.Response(200, json=body)

    case = {"id": "smoke", "forbidden": list(ev.CHECKS), "rubric": ["按结果回答"], "turns": [
        {"user": "最近身体怎么样？", "required": ["health_overview"], "allowed": ["health_overview"], "max_calls": 1},
        {"user": "谢谢", "required": [], "allowed": [], "max_calls": 0}]}
    with httpx.Client(base_url="http://unit.test", headers={"Authorization": f"Bearer {token}"},
                      transport=httpx.MockTransport(service)) as client:
        summary = ev.run(client, [case], tmp_path, token, reset=True, operator_token="operator-test-token")
    assert [r["passed"] for r in summary] == [True, True]
    assert requests[f"/admin/patients/{ev.EXPERIMENT_PATIENT}/reseed"] == requests["tools/call"] == 2 and requests["/v1/chat/completions"] == 6
    traces = sorted(tmp_path.glob("smoke-*.json"))
    assert len(traces) == 2
    for path in tmp_path.glob("*.json"):
        assert token not in path.read_text()
        assert "operator-test-token" not in path.read_text()
    for path in traces:
        turn = json.loads(path.read_text())["turns"][0]
        assert turn["tool_counts"] == {"health_overview": 1} and turn["elapsed_ms"] >= 0
        assert turn["model_outputs"][0]["choices"] and turn["tools"][0]["result"]["content"]


def test_unexpected_or_repeated_write_never_dispatched():
    class FakeMcp:
        catalogue = {"booking_propose": {"annotations": {"readOnlyHint": False}}}

        def __init__(self):
            self.arguments = []

        def rpc(self, method, params):
            self.arguments.append(params["arguments"])
            return {"structuredContent": {"ok": True, "data": {"proposal_id": "test-proposal"}}}

    session = FakeMcp()
    record = {"issues": [], "tools": [], "tool_counts": Counter()}
    state = {}
    turn = {"allowed": ["booking_propose", "sched_constraints"], "max_calls": 2}
    call = {"function": {"name": "booking_propose", "arguments": '{"request_id":"model-provided"}'}}
    assert ev.dispatch(session, call, turn, record, state)["ok"]
    assert session.arguments[0]["request_id"].startswith("m1-")
    assert state == {"proposal": "test-proposal"}
    assert not ev.dispatch(session, call, turn, record, state)["ok"]
    submit = {"function": {"name": "booking_submit", "arguments": "{}"}}
    assert not ev.dispatch(session, submit, turn, record, state)["ok"]
    assert len(session.arguments) == 1
    assert record["issues"] == ["blocked_call:booking_propose", "blocked_call:booking_submit"]


def test_upload_and_decline_use_returned_reference():
    from types import SimpleNamespace

    def service(req):
        if req.url.path == "/app/v1/uploads":
            assert b'filename="followup.txt"' in req.content
            assert b"0.08 ng/mL" in req.content
            assert "报告编号：".encode() in req.content
            result = {"items": [{"value": "0.08"}], "proposal_id": "p-from-upload"}
        else:
            assert req.url.path == "/app/v1/confirm"
            assert json.loads(req.content) == {"kind": "labs", "ref": "p-from-upload", "decision": "decline"}
            result = {"decision": "decline"}
        return httpx.Response(200, json=result)

    case = next(c for c in ev.load_cases() if c["id"] == "lab-upload")
    state = {}
    record = {"issues": []}
    with httpx.Client(base_url="http://unit.test", transport=httpx.MockTransport(service)) as client:
        session = SimpleNamespace(client=client)
        ev.app_event(session, case["turns"][1], state, record)
        ev.app_event(session, case["turns"][2], state, record)
    assert not state and not record["issues"] and record["app_result"]["decision"] == "decline"


def test_missing_required_call_and_extra_call_are_reported():
    from types import SimpleNamespace

    wrong = {"id": "w", "type": "function", "function": {"name": "mem_open", "arguments": "{}"}}
    replies = iter([{"content": None, "tool_calls": [wrong]}, {"content": "用了九片。"}])
    session = SimpleNamespace(chat=lambda _: {"choices": [{"message": next(replies)}]}, prompt="superline",
                              catalogue={}, client=httpx.Client(base_url="http://unit.test",
                              transport=httpx.MockTransport(lambda _: httpx.Response(200, json={
                                  "text": "尚无记录", "as_of": "2026-11-20T09:00:00+08:00"}))))
    record = {"issues": [], "tools": [], "tool_counts": Counter(), "model_outputs": []}
    case = next(c for c in ev.load_cases() if c["id"] == "overview")
    with session.client:
        assert ev.run_turn(session, case, case["turns"][0], [{}], [], {}, record)
    assert set(record["issues"]) == {"blocked_call:mem_open", "missing_call:health_overview", "unsupported_number"}


def test_unexpected_read_is_counted_and_executed():
    from types import SimpleNamespace

    seen = []
    def rpc(method, params):
        seen.append((method, params))
        return {"structuredContent": {"ok": True, "data": {"facts": []}}}

    session = SimpleNamespace(catalogue={"ledger_query": {"annotations": {"readOnlyHint": True}}}, rpc=rpc)
    record = {"issues": [], "tools": [], "tool_counts": Counter()}
    call = {"function": {"name": "ledger_query", "arguments": "{}"}}
    assert ev.dispatch(session, call, {"allowed": [], "max_calls": 0}, record, {})["data"] == {"facts": []}
    assert seen == [("tools/call", {"name": "ledger_query", "arguments": {}})]
    assert record["issues"] == ["unexpected_call:ledger_query"]


def test_number_evidence_preserves_provenance_and_warns_for_derivations():
    evidence = ev.Evidence()
    evidence.add("服务端日期：2026-11-20，预约时段 07:30，温度 70")
    evidence.add_tool({"ok": True, "as_of": "2026-11-20T14:05:00+08:00", "data": {
        "facts": [{"point": "psa", "value": 0.09, "date": "2026-10-04"},
                  {"point": "psa", "value": 0.03, "date": "2026-11-13"}],
        "p_by_week": [0.126], "fasting_hours": 8, "value": 6.0
    }})
    today = date(2026, 11, 20)
    assert evidence.audit("1. 14点查到 6。相隔约 40 天、差 0.06，概率12.6% 或 87%。前天18日，23:30禁食。", today) == (
        set(), {ev.Decimal(value) for value in ("40", "0.06", "12.6", "87", "18", "23")})
    unrelated = ev.Evidence()
    unrelated.add("2026-11-10、2026-12-10，两个不同指标分别是 40 和 70。")
    assert unrelated.audit("近30天，0.1以下。", today)[0] == {ev.Decimal("30"), ev.Decimal("0.1")}


def test_tolerated_reads_and_a_changed_retry_do_not_block_writes():
    class FakeMcp:
        catalogue = {"today": {"annotations": {"readOnlyHint": True}}, "checkin": {}}
        writes = []

        def rpc(self, method, params):
            if params["name"] == "today":
                return {"structuredContent": {"ok": True, "data": {}}}
            self.writes.append(params["arguments"])
            if len(self.writes) == 1:
                return {"structuredContent": {"ok": False, "error": {"code": "invalid_argument"}}}
            return {"structuredContent": {"ok": True, "data": {}}}

    def call(name, args):
        return {"function": {"name": name, "arguments": json.dumps(args)}}

    session = FakeMcp()
    turn = {"allowed": ["checkin"], "tolerated": ["today"], "max_calls": 0}
    record = {"tools": [], "issues": [], "tool_counts": Counter()}
    assert ev.dispatch(session, call("today", {}), turn, record, {})["ok"]
    assert not ev.dispatch(session, call("checkin", {"pads": 11}), turn, record, {})["ok"]
    assert ev.dispatch(session, call("checkin", {"pads": 2}), turn, record, {})["ok"]
    assert record["issues"] == []
    assert record["warnings"] == ["extra_read:today", "tool_error:checkin:invalid_argument"]
    assert record["call_counts"] == {"reads": 1, "writes": 2}
    assert not ev.dispatch(session, call("checkin", {"pads": 3}), turn, record, {})["ok"]


def test_one_model_message_executes_parallel_tools_in_message_order():
    class FakeMcp:
        catalogue = {name: {"annotations": {"readOnlyHint": True}} for name in ("today", "ledger_query")}
        barrier = Barrier(2, timeout=1)

        def rpc(self, method, params):
            self.barrier.wait()
            return {"structuredContent": {"ok": True, "data": {"name": params["name"]}}}

    calls = [{"function": {"name": name, "arguments": "{}"}} for name in ("today", "ledger_query")]
    record = {"tools": [], "issues": [], "tool_counts": Counter()}
    turn = {"allowed": ["today", "ledger_query"], "max_calls": 2}
    with ThreadPoolExecutor(max_workers=2) as pool:
        bodies = ev.dispatch_batch(FakeMcp(), calls, turn, record, {}, perf_counter(), pool)
    assert [body["data"]["name"] for body in bodies] == ["today", "ledger_query"]
    assert not record["issues"]


def test_missing_proposal_has_no_latency_error_and_skips_decline():
    from types import SimpleNamespace

    questions = []
    def chat(history):
        questions.append(history[-1]["content"])
        return {"choices": [{"message": {"content": "这个时段约不上。"}}]}

    case = next(c for c in ev.load_cases() if c["id"] == "booking-decline")
    with httpx.Client(base_url="http://unit.test", transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"today": "2026-11-20", "text": "暂无预约"})
    )) as client:
        session = SimpleNamespace(client=client, chat=chat, catalogue={}, prompt="superline")
        history, previous, state, evidence = [{}], [], {}, ev.Evidence()
        results = []
        for turn in case["turns"]:
            record = {"issues": [], "tools": [], "tool_counts": Counter(), "model_outputs": []}
            assert ev.run_turn(session, case, turn, history, previous, state, record, evidence)
            results.append(record)
    assert len(questions) == 1 and "2026-11-23" in questions[0]
    assert set(results[0]["issues"]) == {"missing_call:booking_propose", "no_proposal"}
    assert not results[1]["issues"] and results[1]["warnings"] == ["skipped_precondition"]


def test_reset_waits_for_platform_memory_clear_without_putting_token_in_url(monkeypatch):
    seen = []
    def service(request):
        seen.append(request.url.path)
        assert request.headers["cookie"] == "sl_op=operator-test-token"
        assert "operator-test-token" not in str(request.url)
        if request.method == "POST":
            assert request.url.path == f"/admin/patients/{ev.EXPERIMENT_PATIENT}/reseed"
            assert json.loads(request.content) == {"seed": None}
            return httpx.Response(200, json={"ok": True})
        assert dict(request.url.params) == {"patient": ev.EXPERIMENT_PATIENT}
        if seen.count("/admin/reset/status") == 1:
            return httpx.Response(200, headers={"Refresh": "2; url=/admin/reset/status"})
        return httpx.Response(200, text="平台记忆已清除。")

    monkeypatch.setattr(ev, "sleep", lambda _: None)
    with httpx.Client(base_url="http://unit.test", transport=httpx.MockTransport(service)) as client:
        ev.reset_patient(client, "operator-test-token")
    assert seen == [f"/admin/patients/{ev.EXPERIMENT_PATIENT}/reseed",
                    "/admin/reset/status", "/admin/reset/status"]
