import asyncio
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from superline import db, profile, proxy, public_site, seeds
from superline.appapi import feedback
from superline.config import CONFIG
from tests.s1_support import DEVICE, OPERATOR, OTHER, PATIENT, call, client, rpc, s1_home
from tests.test_accounts import device

HOSPITAL_TOOLS = {"sched_constraints", "sched_rollout", "booking_propose", "booking_submit"}
CHAT = "/v1/chat/completions"
FEEDBACK = "/app/v1/feedback"


def _enroll(client):
    headers = device()
    response = client.post("/app/v1/enroll", headers=headers)
    assert response.status_code == 201
    return headers, response.json()["patient_id"]


def _catalogue(client, headers):
    return {tool["name"] for tool in rpc(client, "tools/list", headers=headers).json()["result"]["tools"]}


def test_profile_entitlement_filters_both_catalogues_and_hospital_access(client):
    public, patient = _enroll(client)
    assert profile.get(patient) == {}
    assert seeds.load("lung-demo")["profile"]["simulated_hospital"] is True
    for headers, permitted in ((public, False), (DEVICE, True)):
        names = _catalogue(client, headers)
        assert HOSPITAL_TOOLS & names == (HOSPITAL_TOOLS if permitted else set())
        assert "appointment_record" in names
        boot = client.get("/app/v1/bootstrap", headers=headers).json()
        groups = boot["medical_layer"]["tool_groups"]
        assert {name for group in groups.values() for name in group} == names
        persona = boot["assistant"]["persona_prompt"]
        assert ("临江医院" in persona) == permitted
        assert permitted or "App 或小程序" in persona

    for name in HOSPITAL_TOOLS:
        result = call(client, name, headers=public)
        assert result["error"]["code"] == "feature_unavailable"
        assert "小程序" in result["error"]["message"]
    assert call(client, "sched_constraints", headers=DEVICE)["ok"]
    assert client.get("/hospital/departments", headers=DEVICE).status_code == 200
    for path in ("/hospital/", "/hospital/departments", "/hospital/notices", "/hospital/book/lab",
                 "/hospital/mine", "/hospital/reports", "/hospital/visits", "/hospital/report/fake"):
        assert client.get(path, headers=public).status_code == 401
    for path in ("/hospital/hold", "/hospital/confirm", "/hospital/login"):
        assert client.post(path, headers=public).status_code == 401
    assert client.get("/app/v1/proposals/prop_000000000001", headers=public).status_code == 403
    assert client.post("/app/v1/confirm", headers=public, json={"kind": "proposal", "decision": "confirm",
                                                               "ref": "prop_000000000001"}).status_code == 403
    assert db.connect().execute("SELECT count(*) FROM proposals").fetchone()[0] == 0

    link = client.get("/app/v1/page-link?page=trajectory", headers=public).json()["url"]
    token = parse_qs(urlsplit(link).query)["t"][0]
    assert client.get("/m/api/forecast", params={"t": token, "weeks": 4, "n": 200}).status_code == 200


def test_external_appointment_persists_without_a_slot_and_delivers_reminder(client, wall_clock):
    headers, patient = _enroll(client)
    args = {"date": "2026-11-19", "time": "10:30", "place": "市中心医院 2 楼", "department": "眼科",
            "doctor": "杜医生", "purpose": "复诊", "request_id": "external-book-001"}
    result = call(client, "appointment_record", args, headers=headers)
    receipt = result["data"]
    assert receipt["status"] == "recorded" and receipt["reminder_at"] == "2026-11-19T09:30:00+08:00"
    assert call(client, "appointment_record", args, headers=headers)["duplicate"]
    repeated = call(client, "appointment_record", {**args, "request_id": "external-book-002"}, headers=headers)
    assert repeated["data"]["status"] == "already_recorded" and repeated["data"]["id"] == receipt["id"]
    invalid = call(client, "appointment_record", {**args, "request_id": "external-book-003", "time": "25:00"}, headers=headers)
    assert invalid["error"]["code"] == "invalid_argument"
    late = call(client, "appointment_record", {**args, "request_id": "external-book-004", "time": "10:31",
                                                "reminder_at": "2026-11-19T10:45:00+08:00"}, headers=headers)
    assert late["error"]["code"] == "invalid_argument"
    assert db.connect().execute("SELECT count(*) FROM bookings").fetchone()[0] == 0
    today = call(client, "today", headers=headers)["data"]
    assert today["appointments"][0]["doctor"] == "杜医生"
    assert today["reminders"][0]["id"] == receipt["reminder_id"]
    assert call(client, "today", headers=OTHER)["data"]["appointments"] == []
    snapshot = client.get("/app/v1/snapshot", headers=headers).json()
    assert snapshot["bookings"][0]["source"] == "external" and args["place"] in snapshot["text"]

    wall_clock.set("2026-11-19T09:30:00+08:00")
    from superline.appapi import dispatch_due
    client.portal.call(dispatch_due)
    messages = client.get("/app/v1/inbox?wait=0", headers=headers).json()["messages"]
    assert any(m["reminder_id"] == receipt["reminder_id"] for m in messages)
    assert client.post("/app/v1/account/delete", headers=headers, json={"confirm": True}).json()["status"] == "deleted"
    assert db.connect().execute("SELECT count(*) FROM external_appointments WHERE patient=?", (patient,)).fetchone()[0] == 0


def test_public_site_uses_release_and_media_files(client, tmp_path, monkeypatch):
    file = tmp_path / "release.json"
    monkeypatch.setattr(CONFIG, "release_manifest", file)
    monkeypatch.setattr(public_site, "ASSETS", tmp_path)
    assert "产品视频暂未上线" in client.get("/").text
    assert client.get("/app/v1/version").status_code == 503
    record = {"version_name": "1.0.1", "version_code": 101, "min_supported_code": 100,
              "url": "/download/superline-1.0.1.apk", "sha256": "a" * 64, "size_bytes": 1048576,
              "notes": ["初次发布"], "published_at": "2026-11-27T08:00:00+08:00",
              "legal_version": public_site.LEGAL_VERSION}
    file.write_text(json.dumps(record), encoding="utf-8")
    for media in ("super-line.mp4", "super-line-poster.jpg"):
        (tmp_path / media).touch()
    assert client.get("/app/v1/version").json() == record
    html = client.get("/").text
    for phrase in (record["url"], record["sha256"], "1.0.1", "1.00 MiB", "Android 10", "病程管理",
                   "手机代办", "Android 12", "无线调试配对", "记忆", "世界模型推演", "前沿与临床试验", "/download-qr.svg",
                   "/static/site/super-line.mp4", "/static/site/super-line-poster.jpg", "/legal/privacy", "/legal/terms"):
        assert phrase in html
    qr_payload = []
    make_qr = public_site.segno.make_qr

    def capture(url, **kwargs):
        qr_payload.append(url)
        return make_qr(url, **kwargs)

    monkeypatch.setattr(public_site.segno, "make_qr", capture)
    qr = client.get("/download-qr.svg")
    assert qr.status_code == 200 and qr.headers["content-type"] == "image/svg+xml" and "<svg" in qr.text
    assert qr_payload == [CONFIG.public_base.rstrip("/") + record["url"]]
    assert client.get(record["url"]).status_code == 404
    file.write_text(json.dumps({**record, "url": "//foreign.example/download/test.apk"}))
    assert client.get("/app/v1/version").status_code == 503

    assert client.get("/line", follow_redirects=False).status_code == 401
    assert client.get("/static/line/index.html").status_code == 401
    assert client.get("/line", headers=OPERATOR, follow_redirects=False).headers["location"] == "/static/line/index.html"
    assert client.get("/static/line/index.html", headers=OPERATOR).status_code == 200
    assert client.get("/static/site/site.css").status_code == 200


@pytest.mark.parametrize(("path", "title", "content"), [
    ("privacy", "隐私政策", ("IP 地址保留 7 天", "DeepSeek", "EviMed", "屏幕内容", "恢复码", "中国大陆", "短信",
                           "联系人", "通话", "位置", "日历", "相机", "麦克风", "通知", "安装应用")),
    ("terms", "用户协议", ("医生的诊断", "手机操作授权", "恢复码", "可用性")),
])
def test_public_legal_pages_have_the_app_version(client, path, title, content):
    policy = client.get("/legal/version").json()
    assert policy["version"] == policy["legal_version"] == public_site.LEGAL_VERSION
    response = client.get(f"/legal/{path}")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/html")
    assert all(phrase in response.text for phrase in (title, *content, public_site.LEGAL_VERSION, "SuperLine 团队", "设置 › 关于 › 意见反馈"))


def test_feedback_auth_rate_limits_operator_view_and_deletion(client, monkeypatch):
    first, patient = _enroll(client)
    second, _ = _enroll(client)
    third, _ = _enroll(client)
    payload = {"text": "<script>反馈</script>", "contact": "测试联系", "app_version": "1.0.0", "android_version": "14"}
    monkeypatch.setattr(CONFIG, "feedback_per_account_hour", 1)
    monkeypatch.setattr(CONFIG, "feedback_per_ip_hour", 2)
    monkeypatch.setattr(feedback, "time", SimpleNamespace(time=lambda: 3605))
    assert client.post(FEEDBACK, json=payload).status_code == 401
    assert client.post(FEEDBACK, headers=DEVICE, json=payload).status_code == 401
    assert client.post(FEEDBACK, headers=first, json={**payload, "text": " "}).status_code == 400
    assert client.post(FEEDBACK, headers=first, content=b"x" * (feedback.MAX_BODY + 1)).status_code == 413
    assert client.post(FEEDBACK, headers=first, json=payload).status_code == 201
    account_denied = client.post(FEEDBACK, headers=first, json=payload)
    assert account_denied.status_code == 429 and account_denied.headers["retry-after"] == "3595"
    assert client.post(FEEDBACK, headers=second, json={"text": "回报", "app_version": "1.0"}).status_code == 201
    crash = {"kind": "crash", "text": "java.lang.IllegalStateException\n" + "at x\n" * 1500, "app_version": "1.0.3"}
    assert client.post(FEEDBACK, headers=first, json=crash).status_code == 201  # Its own allowance, not the person's.
    assert client.post(FEEDBACK, headers=first, json={**crash, "kind": "other"}).status_code == 400
    assert db.connect().execute("SELECT count(*) FROM feedback WHERE patient=? AND text LIKE '【崩溃】java%'",
                                (patient,)).fetchone()[0] == 1
    diagnostic = {"kind": "diagnostic", "text": "sdk=34 maker=Xiaomi display=untrusted own_focus=false", "app_version": "1.0.14"}
    assert client.post(FEEDBACK, headers=first, json=diagnostic).status_code == 201  # Its own allowance too.
    assert db.connect().execute("SELECT count(*) FROM feedback WHERE patient=? AND text LIKE '【诊断】sdk=34%'",
                                (patient,)).fetchone()[0] == 1
    assert client.post(FEEDBACK, headers={**third, "X-Forwarded-For": "203.0.113.10"}, json=payload).status_code == 429

    async def different_ip():
        transport = httpx.ASGITransport(app=client.app, client=("203.0.113.10", 12345))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            return await http.post(FEEDBACK, headers=third, json=payload)

    assert client.portal.call(different_ip).status_code == 201
    assert client.get("/admin/feedback", headers=first).status_code == 401
    report = client.get("/admin/feedback", headers=OPERATOR)
    assert report.status_code == 200 and "&lt;script&gt;反馈&lt;/script&gt;" in report.text
    assert "<script>" not in report.text and patient in report.text
    monkeypatch.setattr(feedback, "time", SimpleNamespace(time=lambda: 7205))
    assert client.post(FEEDBACK, headers=first, json=payload).status_code == 201
    assert client.post("/app/v1/account/delete", headers=first, json={"confirm": True}).json()["status"] == "deleted"
    assert db.connect().execute("SELECT count(*) FROM feedback WHERE patient=?", (patient,)).fetchone()[0] == 0


def _model(s1_home, monkeypatch, handler):
    (s1_home / "test-credentials" / "deepseek.key").write_text("test-key")
    monkeypatch.setattr(proxy, "transport", httpx.MockTransport(handler))


def test_model_budget_counts_json_and_sse_per_account_and_global(client, s1_home, wall_clock, monkeypatch):
    monkeypatch.setattr(CONFIG, "model_account_daily_tokens", 500)
    monkeypatch.setattr(CONFIG, "model_global_daily_tokens", 850)
    seen = []

    def handler(request):
        data = json.loads(request.content)
        seen.append(data)
        result = {"usage": {"prompt_tokens": 60, "completion_tokens": data["max_tokens"]}}
        if data.get("stream"):
            return httpx.Response(200, content=f"data: {json.dumps(result)}\n\ndata: [DONE]\n\n",
                                  headers={"Content-Type": "text/event-stream"})
        return httpx.Response(200, json=result)

    _model(s1_home, monkeypatch, handler)
    data = {"messages": [], "max_tokens": 350}
    assert client.post(CHAT, headers=DEVICE, json=data).status_code == 200
    denied = client.post(CHAT, headers=DEVICE, json={**data, "stream": True})
    assert denied.status_code == 429 and denied.json() == {"error": {"code": "daily_budget_exhausted",
                                                                    "message": "今天的使用额度已用完，明天会自动恢复。"}}
    assert client.post(CHAT, headers=OTHER, json={**data, "stream": True}).status_code == 200
    assert seen[1]["max_tokens"] < data["max_tokens"]
    third, _ = _enroll(client)
    assert client.post(CHAT, headers=third, json=data).status_code == 429
    usage = client.get("/api/v1/usage", headers=OPERATOR).json()["today_budget"]
    assert (usage["day"], usage["timezone"]) == ("2026-11-18", "Asia/Shanghai")
    assert usage["accounts"][0] == {"patient": PATIENT, "used": 410, "reserved": 0}
    assert usage["global"] == {"used": 470 + seen[1]["max_tokens"], "reserved": 0}
    assert client.get("/api/v1/usage", headers=third).status_code == 401
    wall_clock.set("2026-11-18T23:59:59+08:00")
    assert client.post(CHAT, headers=third, json=data).status_code == 429
    wall_clock.set("2026-11-19T00:00:00+08:00")
    assert client.post(CHAT, headers=third, json=data).status_code == 200


def test_model_budget_reserves_concurrent_calls_and_releases_upstream_rejections(client, s1_home, monkeypatch):
    monkeypatch.setattr(CONFIG, "model_account_daily_tokens", 500)
    monkeypatch.setattr(CONFIG, "model_global_daily_tokens", 420)

    async def race():
        started, release = asyncio.Event(), asyncio.Event()

        async def handler(request):
            started.set()
            await release.wait()
            return httpx.Response(400, json={"error": {"code": "bad_request"}})

        _model(s1_home, monkeypatch, handler)
        payload = {"messages": [], "max_tokens": 350}
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            active = asyncio.create_task(http.post(CHAT, headers=DEVICE, json=payload))
            try:
                await asyncio.wait_for(started.wait(), timeout=1)
                denied = await asyncio.wait_for(http.post(CHAT, headers=OTHER, json=payload), timeout=1)
                assert denied.status_code == 429
                usage = (await http.get("/api/v1/usage", headers=OPERATOR)).json()["today_budget"]
                assert usage["global"]["used"] == 0 and usage["global"]["reserved"] == 420
            finally:
                release.set()
                assert (await active).status_code == 400
            assert (await http.post(CHAT, headers=OTHER, json=payload)).status_code == 400

    client.portal.call(race)
    assert proxy.budget.today()["global"] == {"used": 0, "reserved": 0}


def test_managed_model_text_addresses_the_current_speaker_directly(client):
    from superline.integrations.memory import opening_text
    from superline.medical import bootstrap_fields
    from superline.medical.persona import persona_for
    from superline.tools import CATALOGUE

    def strings(data):
        if isinstance(data, str):
            yield data
        elif isinstance(data, dict):
            for value in data.values():
                yield from strings(value)
        elif isinstance(data, list):
            for value in data:
                yield from strings(value)

    def describe(tool):
        yield tool["title"]
        yield tool["description"]
        yield from strings(tool["inputSchema"])

    public, patient = _enroll(client)
    personas = [persona_for(owner) for owner in (patient, PATIENT)]
    assert all("直接称呼当前说话的人为“你”" in text and "替家人问" in text for text in personas)
    skills = bootstrap_fields("https://phone.test", patient)["medical_layer"]["skills"]
    for text in [*personas, *strings(skills), *(text for tool in CATALOGUE for text in describe(tool))]:
        assert not any(word in text.replace("其他", "") for word in ("他", "她", "这位患者", "该患者")), text
    assert "你曾经提到的长期记忆" in opening_text(None, ["字放大一点"], [], [])
    assert "直接称呼" in client.get("/app/v1/bootstrap", headers=public).json()["assistant"]["persona_prompt"]



def test_cache_discounts_json_and_stream_usage(client, s1_home, monkeypatch):
    def handler(request):
        data = json.loads(request.content)
        hit = {"prompt_tokens_details": {"cached_tokens": 90}} if data.get("stream") else {"prompt_cache_hit_tokens": 80}
        result = {"usage": {"prompt_tokens": 100, "completion_tokens": 5, **hit}}
        if data.get("stream"):
            return httpx.Response(200, content=f"data: {json.dumps(result)}\n\n",
                                  headers={"Content-Type": "text/event-stream"})
        return httpx.Response(200, json=result)

    _model(s1_home, monkeypatch, handler)
    for stream in (False, True):
        assert client.post(CHAT, headers=DEVICE, json={"messages": [], "stream": stream}).status_code == 200
    usage = proxy.budget.today()
    assert usage["global"] == {"used": 57, "reserved": 0}
    assert usage["accounts"] == [{"patient": PATIENT, "used": 57, "reserved": 0}]


def test_bootstrap_app_api_base_uses_public_configuration_then_request(client, monkeypatch):
    monkeypatch.setattr(CONFIG, "app_api_base", "https://new-api.example")
    assert client.get("/app/v1/bootstrap", headers=DEVICE).json()["api_base"] == "https://new-api.example"
    monkeypatch.setattr(CONFIG, "app_api_base", "")
    assert client.get("https://entry.example/app/v1/bootstrap", headers=DEVICE).json()["api_base"] == "https://entry.example"
