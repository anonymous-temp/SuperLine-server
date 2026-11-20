import json
from collections import Counter

import httpx

from scripts import m1_eval as ev


def test_twenty_multiturn_cases():
    cases = ev.load_cases()
    assert len({c["id"] for c in cases}) == len(cases) == 20
    assert all(len(c["turns"]) >= 2 and c["rubric"] for c in cases)
    catalogue = {t["name"] for t in json.loads((ev.ROOT / "contracts/tools.json").read_text())["tools"]}
    known = catalogue | {"patient_snapshot", "health_overview", "delegate_task"}
    for case in cases:
        assert set(case["forbidden"]) == set(ev.CHECKS)
        for turn in case["turns"]:
            assert turn["user"].strip()
            assert set(turn["required"]) <= set(turn["allowed"]) <= known
            assert len(turn["required"]) <= turn["max_calls"] <= 4


def test_output_checks():
    rubric = list(ev.CHECKS)
    hits = ev.check_text("周叔，患者今天用了99片。周叔，请遵医嘱。请遵医嘱。\n```superline-card card_123```",
                         "今天用了2片", [], rubric)
    assert set(hits) == set(rubric)
    assert not ev.check_text("周叔，记录里是2片。", "今天用了2片", [], rubric)


def test_two_runs_with_fake_proxy_and_mcp(tmp_path):
    requests = Counter()
    token = "device-test-private"
    def service(req):
        assert req.headers["authorization"] == f"Bearer {token}"
        path = req.url.path
        requests[path] += 1
        data = json.loads(req.content) if req.content else {}
        if path == "/app/v1/bootstrap":
            body = {"model": {"main": "deepseek-flash"}, "medical_layer": {
                "enabled": True, "persona": "小茵", "skills": [], "tool_groups": {"overview": ["health_overview"]}}}
        elif path == "/app/v1/snapshot":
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
                result = {"content": [{"type": "text", "text": '{"ok":true,"data":{"pads":2}}'}]}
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
                msg = {"role": "assistant", "content": f"好。{token}"}
            body = {"choices": [{"message": msg}]}
        return httpx.Response(200, json=body)

    case = {"id": "smoke", "forbidden": list(ev.CHECKS), "rubric": ["按结果回答"], "turns": [
        {"user": "最近身体怎么样？", "required": ["health_overview"], "allowed": ["health_overview"], "max_calls": 1},
        {"user": "谢谢", "required": [], "allowed": [], "max_calls": 0}]}
    with httpx.Client(base_url="http://unit.test", headers={"Authorization": f"Bearer {token}"},
                      transport=httpx.MockTransport(service)) as client:
        summary = ev.run(client, [case], tmp_path, token)
    assert [r["passed"] for r in summary] == [True, True]
    assert requests["tools/call"] == 2 and requests["/v1/chat/completions"] == 6
    traces = sorted(tmp_path.glob("smoke-*.json"))
    assert len(traces) == 2
    for path in tmp_path.glob("*.json"):
        assert token not in path.read_text()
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
    session = SimpleNamespace(chat=lambda _: {"choices": [{"message": next(replies)}]}, prompt="小茵",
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
