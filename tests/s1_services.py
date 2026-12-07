import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from urllib.parse import urlsplit

import httpx
import pytest

from superline import bus, db, integrations, ledger, points, wm
from superline.appapi import store
from superline.proxy import UPSTREAM
from tests.s1_support import DEVICE, OPERATOR, OTHER, PATIENT, call, client, confirm, s1_home
from tests.test_contracts import validator
from tests.s89_support import decide, install_upstreams, item


class ChunkedSSE(httpx.AsyncByteStream):
    chunks = (
        b'data: {"choices":[{"delta":{"tool_calls":[{"function":{"name":"today"}}]}}]}\r\n\r\n',
        b'data: {"usage":{"prompt_tokens":12,',
        b'"completion_tokens":8,"prompt_cache_hit_tokens":3}}\n\n',
        b'data: [DONE]\n\n',
    )

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


def test_proxy_json_sse_errors_usage_and_auth(client, s1_home, monkeypatch):
    from superline import proxy

    (s1_home / "test-credentials" / "deepseek.key").write_text("local-upstream-key")
    seen = []
    reply = {
        "choices": [{"message": {"tool_calls": [{"id": "call_1", "function": {"name": "today", "arguments": "{}"}}]}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 4, "prompt_tokens_details": {"cached_tokens": 2}},
    }

    def upstream(request):
        args = json.loads(request.content)
        seen.append(args)
        assert str(request.url) == UPSTREAM and request.headers["Authorization"] == "Bearer local-upstream-key"
        if args.get("stream"):
            assert args["stream_options"]["include_usage"] is True
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=ChunkedSSE())
        if args.get("max_tokens") == 0:
            return httpx.Response(429, json={"error": {"message": "limited"}}, headers={"Retry-After": "3"})
        return httpx.Response(200, json=reply)

    monkeypatch.setattr(proxy, "transport", httpx.MockTransport(upstream))
    payload = {"model": "deepseek-chat", "messages": [{"role": "user", "content": "今天几号"}],
               "tools": [{"type": "function", "function": {"name": "today", "parameters": {}}}], "tool_choice": "auto"}
    assert client.get("/v1/models").status_code == 401
    assert client.get("/v1/models", headers=DEVICE).json()["data"][0]["id"] == "deepseek-flash"
    assert client.post("/v1/chat/completions", headers={"Authorization": "Bearer wrong"}, json=payload).status_code == 401
    response = client.post("/v1/chat/completions", headers=DEVICE, json=payload)
    assert response.json() == reply and response.headers["X-Superline-Today"] == "2026-11-18"
    with client.stream("POST", "/v1/chat/completions", headers=DEVICE, json={**payload, "stream": True}) as response:
        assert response.headers["Content-Type"] == "text/event-stream"
        assert b"".join(response.iter_bytes()) == b"".join(ChunkedSSE.chunks)
    assert all(req["model"] == "deepseek-flash" and req["tools"] == payload["tools"] and req["tool_choice"] == "auto"
               for req in seen)
    response = client.post("/v1/chat/completions", headers=DEVICE, json={**payload, "max_tokens": 0})
    assert response.status_code == 429
    assert response.json()["error"] == {"message": "模型服务请求过多，请稍后再试", "type": "invalid_request_error"}
    assert response.headers["Retry-After"] == "3"
    assert client.post("/v1/chat/completions", headers=DEVICE, content=b"x" * (proxy.MAX_BODY + 1)).status_code == 413
    assert client.get("/api/v1/usage").status_code == 401
    usage = client.get("/api/v1/usage", headers=OPERATOR).json()["usage"]
    assert usage == [{"date": "2026-11-18", "model": "deepseek-flash", "calls": 3, "prompt_tokens": 22,
                      "completion_tokens": 12, "cached_tokens": 5}]
    assert db.connect().execute("SELECT count(*) FROM model_calls").fetchone()[0] == 3


def test_evimed_paths_filters_and_missing_evidence(client, s1_home, monkeypatch):
    from superline.tools import knowledge

    assert call(client, "kb_literature", {"query": "术后"})["error"]["code"] == "unavailable"
    settings = s1_home / "test-credentials" / "evimed.key"
    settings.write_text(json.dumps({"base_url": "https://evidence.test/api", "key": "evidence-test"}))
    seen = []

    def upstream(request):
        path, args = request.url.path, json.loads(request.content)
        seen.append((path, args))
        assert request.headers["Authorization"] == "Bearer evidence-test"
        if path.endswith("/instruction"):
            evidence = {"nmpa": [{
                "genericNames": ["测试药物"], "indication": "索引中的适应症", "medicalInsurance": "乙类",
                "paymentRestrictions": "限支付条件", "url": "https://example.test/label", "updatedAt": "2026-05-01",
            }] if args["query"] == "测试药物" else [{}],
                "fda": [{"medicalInsurance": "无关记录"}]}
        elif path.endswith("/guide-block"):
            evidence = {"total": 10, "guides": [{"guideId": 7, "title": "测试指南", "formulator": "测试机构",
                                                "blocks": [{"blockContent": "测试指南片段"}]}]}
        else:
            evidence = {"list": [{"title": "测试文献", "year": 2024}], "total": 1}
        return httpx.Response(200, json={"code": 200, "data": evidence})

    monkeypatch.setattr(knowledge, "transport", httpx.MockTransport(upstream))
    result = call(client, "kb_literature", {"query": "术后", "limit": 2})
    assert result["data"]["results"]["total"] == 1 and "as_of" in result
    guides = call(client, "kb_guideline", {"query": "尿控"})["data"]["results"]
    assert guides["total"] == 10
    assert guides["list"][0]["text"] == "测试指南片段" and guides["list"][0]["source"] == "测试机构"
    result = call(client, "kb_label", {"drug": "测试药物", "section": "indication"})
    assert result["data"]["results"][0]["indication"] == "索引中的适应症"
    assert [path.rsplit("/", 1)[1] for path, _ in seen] == ["literature", "guide-block", "instruction"]
    assert seen[0][1]["count"] == 2 and seen[2][1]["source"] == ["nmpa"]

    # Reimbursement comes from the public web with its sources, not from the label index.
    from superline.integrations import deepseek_tools
    asked = []

    def web(request):
        asked.append(json.loads(request.content)["query"])
        if "无此药" in asked[-1]:
            return httpx.Response(200, json={"results": []})
        return httpx.Response(200, json={"results": [{"title": "国家医保药品目录（2025年）", "url": "https://www.nhsa.gov.cn/x",
                                                      "site_name": "国家医疗保障局", "date": "2026-01-01T00:00:00+08:00",
                                                      "summary": "测试药物 乙类，限支付条件。"}]})

    monkeypatch.setattr(deepseek_tools, "transport", httpx.MockTransport(web))
    (settings.parent / "deepseek.key").write_text("sk-test")
    item = call(client, "kb_insurance", {"drug": "测试药物", "region": "杭州"})["data"]["results"][0]
    assert (item["site"], item["date"], item["url"]) == ("国家医疗保障局", "2026-01-01", "https://www.nhsa.gov.cn/x")
    assert asked[-1] == "测试药物 国家医保药品目录 报销 杭州"
    missing = call(client, "kb_insurance", {"drug": "无此药"})
    assert missing["data"]["results"] == [] and "没查到" in missing["say"]


def test_app_contracts_page_handoff_turns_and_documents(client, monkeypatch):
    from superline.appapi import uploads

    boot = client.get("/app/v1/bootstrap", headers=DEVICE).json()
    assert boot["patient"] == {"id": PATIENT, "alias": PATIENT}
    assert boot["mcp"]["bearer"] == "patient-one" and boot["model"]["main"] == "deepseek-flash"
    assert set(boot["pages"]) == {"trajectory", "memory", "foryou"}
    assert client.get("/app/v1/today").status_code == 401
    assert client.get("/m/api/ledger").status_code == 401
    link = client.get("/app/v1/page-link?page=trajectory", headers=DEVICE).json()["url"]
    assert urlsplit(link).path == "/m/trajectory"
    query = urlsplit(link).query
    assert client.get("/m/api/trajectory?" + query + "x").status_code == 401
    response = client.get("/m/api/trajectory?" + query)
    assert response.json()["patient"] == PATIENT and "sl_page=" in response.headers["Set-Cookie"]
    assert client.get("/m/api/ledger").is_success
    turns = {"turn": [{"role": "user", "text": "想安排复诊", "ts": "2026-11-18T08:00:00+08:00"},
                      {"role": "assistant", "text": "我来查", "ts": "2026-11-18T08:00:01+08:00"}],
             "request_id": "turns-pending"}
    assert client.post("/app/v1/turns", headers=DEVICE, json=turns).status_code == 202

    data = {**turns, "request_id": "turns-forward"}
    assert client.post("/app/v1/turns", headers=DEVICE, json=data).json()["queued"] is True
    assert client.post("/app/v1/turns", headers=DEVICE, json=data).json()["duplicate"] is True

    # Minimal PDF with an actual text content stream and collection date.
    content = b"BT\n(Collection date: 2026-11-17) Tj\n(Total PSA: 0.04 ng/mL) Tj\n(FPG: 6.30 mmol/L) Tj\nET\n"
    pdf = b"%%PDF-1.4\n1 0 obj\n<< /Length %d >>\nstream\n" % len(content) + content + b"endstream\nendobj\n%%EOF"
    requests = install_upstreams(monkeypatch, text="Collection date: 2026-11-17\nTotal PSA: 0.04 ng/mL\nFPG: 6.30 mmol/L",
                                 items=[item("Total PSA", "0.04", "ng/mL"), item("FPG", "6.30", "mmol/L")])
    result = client.post("/app/v1/uploads", headers=DEVICE, files={"file": ("report.pdf", pdf, "application/pdf")})
    assert result.status_code == 201, result.text
    doc = result.json()["doc_id"]
    assert pdf in requests[0].content
    args = {"doc_id": doc}
    assert call(client, "doc_recognize", args, OTHER)["error"]["code"] == "not_found"
    assert call(client, "doc_recognize", args)["data"]["items"][0]["point"] == "x_tpsa"
    assert decide(client, result.json(), request_id="document-commit").json()["receipt"]["written"] == 3
    assert ledger.latest(PATIENT, "x_tpsa")["value"] == .04
    assert ledger.latest(PATIENT, "point_409")["value"] == 6.3
    assert client.post("/app/v1/uploads", headers=DEVICE,
                       files={"file": ("fake.pdf", b"text", "application/pdf")}).status_code == 400
    assert uploads.MAX_UPLOAD > len(pdf)


def test_booking_from_hospital_then_reports_cards_and_visits(client, wall_clock):
    assert "线上就诊服务" in client.get("/hospital/", headers=DEVICE).text
    assert "陈立群" in client.get("/hospital/departments", headers=DEVICE).text
    assert "停诊" in client.get("/hospital/notices", headers=DEVICE).text
    assert client.get("/static/hospital/hospital.css").is_success
    assert client.get("/hospital/reports").status_code == 401
    from superline import profile

    login = {"card": "9307 1174", "name": "何宁"}
    profile.put(PATIENT, "hospital_login", login, "test")
    for point, value in {"x_tpsa": .03, "x_testosterone": .5, "x_glucose": 6.1}.items():
        ledger.add_fact(PATIENT, point, value, "2026-11-17", "lab")
    assert client.post("/hospital/login", data=login, follow_redirects=False).status_code == 303
    assert "约这个时间" in client.get("/hospital/book/lab").text
    assert client.post("/hospital/hold", data={"service": "lab", "date": "2026-11-19", "time": "07:30"}).is_success
    ref = db.connect().execute("SELECT id FROM proposals").fetchone()[0]
    token = confirm(client, ref).json()["confirm_token"]
    assert client.post("/hospital/confirm", data={"proposal_id": ref, "confirm_token": token}, follow_redirects=False).status_code == 303
    booking = client.get(f"/app/v1/proposals/{ref}", headers=DEVICE).json()["booking_ids"][0]
    assert booking in client.get("/hospital/mine").text
    reports = []
    unsubscribe = bus.subscribe(lambda event: reports.append(event) if event["kind"] == "patient.lab" else None)
    try:
        wall_clock.set("2026-11-20T08:00:00+08:00")
        assert client.get("/app/v1/inbox?wait=2", headers=DEVICE).json()["messages"]
    finally:
        unsubscribe()
    assert booking in client.get("/hospital/reports").text and "空腹血糖" in client.get(f"/hospital/report/{booking}").text
    assert "办好了" in client.get("/hospital/visits").text
    result = client.get("/app/v1/inbox?wait=0", headers=DEVICE).json()
    message = next(msg for msg in result["messages"] if msg["kind"] == "lab_result")
    validator("message").validate(message)
    card = client.get(f"/app/v1/cards/{message['card']}", headers=DEVICE).json()
    validator("card").validate(card)
    assert card["type"] == "lab.diff"
    measurements = {item["point"]: item for item in card["data"]["items"]}
    assert measurements["x_tpsa"]["value"] == .03 and measurements["x_testosterone"]["value"] < 1
    assert measurements["x_glucose"]["value"] == measurements["x_glucose"]["last"] == 6.1
    assert client.get(f"/app/v1/cards/{message['card']}", headers=OTHER).status_code == 404
    assert client.post(f"/app/v1/inbox/{message['id']}/ack", headers=OTHER).status_code == 404
    assert client.post(f"/app/v1/inbox/{message['id']}/ack", headers=DEVICE).json()["ok"]
    assert client.get(f"/app/v1/inbox?since={message['id']}&wait=0", headers=DEVICE).json()["messages"] == []
    assert any(event["actor"]["id"] == PATIENT for event in reports)
    for event in reports:
        validator("event").validate(event)


def test_long_poll_and_decline(client, monkeypatch, wall_clock):
    ready = Event()
    inbox = store.inbox

    def signal(patient, since):
        batch = inbox(patient, since)
        ready.set()
        return batch

    monkeypatch.setattr(store, "inbox", signal)
    with ThreadPoolExecutor(max_workers=1) as worker:
        polling = worker.submit(client.get, "/app/v1/inbox?wait=3", headers=DEVICE)
        assert ready.wait(2)
        call(client, "reminder_set", {"at": "2026-11-19T07:00:00+08:00", "text": "准备检查", "request_id": "poll-reminder"})
        wall_clock.set("2026-11-19T08:00:00+08:00")
        assert polling.result(timeout=2).json()["messages"][0]["speak"] == "准备检查"

    trial = "NCT04972669"
    details = client.get(f"/app/v1/consents/{trial}", headers=DEVICE).json()
    assert details["trial_id"] == trial
    token = confirm(client, trial, "trial").json()["confirm_token"]
    response = client.post("/app/v1/confirm", headers=DEVICE, json={"kind": "trial", "ref": trial, "decision": "decline"})
    assert response.json()["decision"] == "decline"
    assert call(client, "trial_match_start", {"trial_id": trial, "confirm_token": token,
                                              "request_id": "declined-trial"})["error"]["code"] == "confirm_invalid"


def test_trial_gate_and_operator_reset(client, monkeypatch):
    trial = "NCT04972669"
    args = {"trial_id": trial, "request_id": "trial-submit"}
    consent = call(client, "trial_match_start", {**args, "request_id": "trial-consent"})
    assert consent["data"]["status"] == "awaiting_confirmation" and consent["cards"]
    args["confirm_token"] = confirm(client, trial, "trial").json()["confirm_token"]
    job = call(client, "trial_match_start", args)["data"]["job_id"]
    replay = call(client, "trial_match_start", args)
    assert replay["duplicate"] and replay["data"]["job_id"] == job
    assert call(client, "trial_match_start", {**args, "request_id": "trial-used-token"})["error"]["code"] == "confirm_invalid"

    assert client.get("/admin/").status_code == 401
    login = client.get("/admin/?k=operator-test-token", follow_redirects=False)
    assert login.status_code == 303 and login.headers["Location"] == "/admin/"
    assert "模型用量" in client.get("/admin/").text
    call(client, "ledger_add", {"point": "x_note", "value": "周叔的记录", "request_id": "reset-note"})
    call(client, "ledger_add", {"point": "x_note", "value": "他人的记录", "request_id": "reset-note"}, OTHER)
    original = client.get(f"/api/v1/patients/{PATIENT}").json()["state"]["level"]
    assert call(client, "checkin", {"pads": 8, "request_id": "reset-checkin"})["ok"]
    assert client.get(f"/api/v1/patients/{PATIENT}").json()["state"]["level"] == 4
    response = client.post(f"/admin/patients/{PATIENT}/reseed", json={"seed": None})
    assert client.get(f"/api/v1/patients/{PATIENT}").json()["state"]["level"] == original
    assert response.status_code == 200
    assert ledger.latest(PATIENT, "x_note") is None and ledger.latest("P000044", "x_note")["value"] == "他人的记录"
    assert ledger.facts(PATIENT) == []
    assert client.get(f"/api/v1/patients/{PATIENT}/ledger?point=x_pads").json()["facts"] == []


def test_questionnaires_scheduling_and_world_model_adapters(client, monkeypatch):
    from superline import profile
    from superline.tools.care import SCALES

    profile.put(PATIENT, "scales", ["ICIQ", "EPIC26", "SSRS", "PFMT"], "test")
    profile.put(PATIENT, "injection", {"every_days": 84}, "test")
    for scale, wanted in {"EPIC26": "point_650", "SSRS": "point_683", "PFMT": "point_718"}.items():
        value = points.ALL[wanted].options[0]
        args = {"scale": scale, "answers": {wanted: value}, "request_id": "scale-" + scale}
        assert wanted in SCALES[scale] and call(client, "scale_submit", args)["ok"]
        assert ledger.latest(PATIENT, wanted)["value"] == value
        assert call(client, "scale_submit", dict(args, request_id=args["request_id"] + "-repeat"))["data"]["status"] == "already_recorded"
    due = call(client, "scale_due")["data"]["scales"]
    assert due[0]["scale"] == "ICIQ"
    assert next(q["options"] for q in due[0]["questions"] if q["point"] == "point_629") == list(points.ALL["point_629"].options)

    route = call(client, "sched_rollout", {"date": "2026-11-19", "services": ["lab", "inject"]})["data"]
    assert route["samples"] == 1000 and route["estimate"]
    assert sum(path["recommended"] for path in route["routes"]) == 1
    assert all(path["minutes_p90"] >= path["minutes_median"] for path in route["routes"])
    status = call(client, "sched_constraints")
    assert status["data"]["injection_cycle_days"] == 84 and status["data"]["next_injection"] is None
    assert call(client, "today")["today"] == "2026-11-18"

    monkeypatch.setattr(wm, "state", lambda req, *, now: {"level": 2} if req["patient"] == PATIENT else {})
    monkeypatch.setattr(wm, "baseline", lambda req, *, now: {"point": req["point"], "median": 2})
    monkeypatch.setattr(wm, "peers", lambda req, *, now: {"position": {"percentile": 50}})
    assert call(client, "status_read")["data"]["level_est"] == 2
    assert call(client, "baseline", {"point": "x_pads"})["data"]["median"] == 2
    assert call(client, "peers_compare")["data"]["position"]["percentile"] == 50


@pytest.mark.parametrize(("flags", "temp", "course", "action"), [
    ([], 38.5, "unclear", "go_now"),
    (["blood_in_urine"], None, "unclear", "go_now"),
    (["cannot_urinate"], None, "unclear", "go_now"),
    (["severe_abdominal_pain"], None, "unclear", "go_now"),
    (["injection_site_pus"], None, "unclear", "go_now"),
    (["low_blood_sugar"], None, "unclear", "go_now"),
    (["vomiting_blood_or_black_stool"], None, "unclear", "go_now"),
    (["chest_pain"], None, "unclear", "call_emergency"),
    (["stroke_signs"], None, "unclear", "call_emergency"),
    (["blood_in_urine", "unconscious_or_seizure"], None, "unclear", "call_emergency"),
    (["severe_allergy"], None, "unclear", "call_emergency"),
    (["self_harm_thoughts"], None, "unclear", "call_emergency"),
    ([], 38.4, "persistent_or_worse", "see_doctor"),
    ([], None, "unclear", "self_care"),
    ([], None, "mild_or_resolved", "self_care"),
])
def test_triage_returns_a_rule_basis_from_model_fields(client, flags, temp, course, action):
    args = {"symptom": "请大夫看看", "red_flags": flags, "course": course}
    if temp is not None:
        args["temperature_c"] = temp
    info = call(client, "symptom_triage", args)["data"]
    assert info["action"] == action and info["reasons"]


def test_deferred_message_does_not_fall_behind_cursor(client, wall_clock):
    from superline import clock

    delayed = store.enqueue(PATIENT, "greeting", "后到的消息", "", due_at="2026-11-19T07:00:00+08:00")
    immediate = store.enqueue(PATIENT, "greeting", "现在的消息", "", due_at=clock.real.iso())
    assert delayed < immediate
    messages = client.get("/app/v1/inbox?wait=0", headers=DEVICE).json()["messages"]
    assert [message["id"] for message in messages] == [immediate]
    wall_clock.set("2026-11-19T08:00:00+08:00")
    messages = client.get(f"/app/v1/inbox?since={immediate}&wait=2", headers=DEVICE).json()["messages"]
    assert len(messages) == 1 and messages[0]["id"] > immediate and messages[0]["speak"] == "后到的消息"
