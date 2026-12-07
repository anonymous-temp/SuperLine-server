"""Round 24: the open web and speech go through DeepSeek's tool APIs with the server's key (owner 2026-12-02)."""
import json
import struct

import httpx
import pytest
from starlette.testclient import TestClient

from superline import auth, recognition
from superline.app import create_app
from superline.appapi import three_sentences
from superline.config import CONFIG
from superline.integrations import deepseek_tools
from superline.integrations.base import Unavailable
from superline.tools import web
from superline.tools.registry import ToolContext, ToolError

CTX = ToolContext("P000043", None, None)
ROW = {"title": " 奥希替尼耐药后的选择 ", "url": "https://example.org/a", "site_name": "示例医学网", "authority": 3,
       "date": "2026-11-29T16:00:00+00:00", "summary": "摘要。" * 400, "snippet": "片段"}


@pytest.fixture
def deepseek(monkeypatch):
    """A recorded DeepSeek: answers by path and remembers what it was asked. The key never leaves the header."""
    seen = []
    answers = {}

    def respond(request):
        assert request.headers["authorization"] == "Bearer sk-test"
        seen.append(request)
        answer = answers[request.url.path]
        return answer(request) if callable(answer) else answer

    monkeypatch.setattr(CONFIG, "secret", lambda name: "sk-test" if name == "deepseek.key" else None)
    monkeypatch.setattr(deepseek_tools, "transport", httpx.MockTransport(respond))
    return seen, answers


async def test_search_rows_keep_source_and_the_beijing_day(deepseek):
    seen, answers = deepseek
    answers["/v1/tools/search"] = httpx.Response(200, json={"results": [ROW, {"title": "no address"}, "junk"]})
    result = await web.web_search(CTX, {"query": "  奥希替尼   耐药 ", "limit": 3})
    assert json.loads(seen[0].content) == {"query": "奥希替尼 耐药", "count": 3, "need_content": False}
    row, = result["data"]["results"]
    assert (row["title"], row["url"], row["site"], row["date"]) == ("奥希替尼耐药后的选择", "https://example.org/a", "示例医学网", "2026-11-30")
    assert len(row["summary"]) == web.SUMMARY_CHARS and "出处" in result["say"]


async def test_search_refuses_what_deepseek_would_refuse_and_reports_an_outage(deepseek):
    _, answers = deepseek
    with pytest.raises(ToolError) as too_long:
        await web.web_search(CTX, {"query": "长" * 129})
    assert too_long.value.error["code"] == "invalid_argument"
    for status, code in ((429, "rate_limited"), (504, "unavailable"), (500, "unavailable")):
        answers["/v1/tools/search"] = httpx.Response(status, json={"error": {"message": "secret detail"}})
        with pytest.raises(ToolError) as refused:
            await web.web_search(CTX, {"query": "天气"})
        assert refused.value.error["code"] == code and "secret detail" not in refused.value.message
    answers["/v1/tools/search"] = httpx.Response(200, json={"results": []})
    assert (await web.web_search(CTX, {"query": "天气"}))["say"] == "网上没查到相关内容。"


async def test_page_text_is_unescaped_and_read_in_parts(deepseek):
    seen, answers = deepseek
    body = "Search \\/ Fetch API is now available\\, 第一段\\. 中文句号。不动" + "字" * 9000
    answers["/v1/tools/fetch"] = httpx.Response(200, json={"title": " 页面 ", "content": body})
    first = await web.web_read(CTX, {"page": "https://example.org/p"})
    assert json.loads(seen[0].content) == {"url": "https://example.org/p"}
    assert first["data"]["text"].startswith("Search / Fetch API is now available, 第一段. 中文句号。不动")
    assert first["data"]["title"] == "页面" and first["data"]["next_start"] == web.PAGE_CHARS
    rest = await web.web_read(CTX, {"page": "https://example.org/p", "start": first["data"]["next_start"]})
    assert "next_start" not in rest["data"] and first["data"]["text"] + rest["data"]["text"] == body.replace("\\", "")
    for bad in ("example.org/p", "ftp://example.org/p", "https://user:pw@example.org/p", ""):
        with pytest.raises(ToolError):
            await web.web_read(CTX, {"page": bad})


def test_conversation_tools_are_in_the_catalogue_with_arguments_the_app_accepts():
    from superline.tools import SCHEMAS

    for name in ("web_search", "web_read"):
        spec = SCHEMAS[name]
        assert spec["annotations"]["readOnlyHint"] is True and "openWorldHint" not in spec["annotations"]
        # Installed apps leave a server tool out of the conversation when it takes one of these arguments.
        assert not {"url", "token", "patient", "api_key", "authorization"} & spec["inputSchema"]["properties"].keys()


def pcm(seconds, level):
    return struct.pack("<h", level) * (16000 * seconds)


async def test_final_text_comes_from_deepseek_and_falls_back_to_the_private_service(deepseek):
    seen, answers = deepseek
    answers["/v1/tools/asr"] = httpx.Response(200, json={"text": " 我想提前去复查。 ", "duration_ms": 2000})
    assert await recognition.final_text(bytearray(pcm(2, 900))) == "我想提前去复查。"
    upload = seen[0].content
    assert b"RIFF" in upload and b"WAVE" in upload and seen[0].headers["content-type"].startswith("multipart/form-data")
    assert await recognition.final_text(bytearray(pcm(2, 1))) == "" and len(seen) == 1  # silence is never sent
    assert await recognition.final_text(bytearray(pcm(121, 900))) is None and len(seen) == 1  # longer than DeepSeek takes
    assert await recognition.final_text(bytearray()) is None
    answers["/v1/tools/asr"] = httpx.Response(503, json={})
    assert await recognition.final_text(bytearray(pcm(1, 900))) is None


def test_private_final_text_is_one_setting_away(monkeypatch):
    assert recognition.cloud_final()
    monkeypatch.setenv("SUPERLINE_VOICE_FINAL", "local")
    assert not recognition.cloud_final()


@pytest.fixture
def client(monkeypatch, tmp_db):
    monkeypatch.setattr(auth, "_devices", lambda: {"r24-device": "P000043"})
    return TestClient(create_app())


DEVICE = {"Authorization": "Bearer r24-device"}


def test_search_relay_speaks_deepseeks_shape_to_an_enrolled_device(client, deepseek):
    _, answers = deepseek
    answers["/v1/tools/search"] = httpx.Response(200, json={"results": [ROW]})
    assert client.post("/v1/tools/search", json={"query": "天气", "count": 5}).status_code == 401
    reply = client.post("/v1/tools/search", json={"query": "天气", "count": 5, "need_content": False}, headers=DEVICE)
    assert reply.status_code == 200 and reply.json()["results"] == [ROW]
    assert client.post("/v1/tools/search", json={"query": "", "count": 5}, headers=DEVICE).status_code == 400
    assert client.post("/v1/tools/search", json={"query": "天气", "count": 51}, headers=DEVICE).status_code == 400
    answers["/v1/tools/search"] = httpx.Response(429, json={})
    assert client.post("/v1/tools/search", json={"query": "天气"}, headers=DEVICE).status_code == 429


def test_speech_relay_streams_pcm_in_the_openai_shape(client, deepseek):
    seen, answers = deepseek
    answers["/v1/tools/tts"] = httpx.Response(200, content=b"\x01\x00" * 2400)
    body = {"model": "superline-voice", "input": "今天感觉怎么样？", "voice": "stella", "response_format": "pcm"}
    assert client.post("/v1/audio/speech", json=body).status_code == 401
    reply = client.post("/v1/audio/speech", json=body, headers=DEVICE)
    assert reply.status_code == 200 and reply.headers["content-type"] == "audio/pcm" and reply.content == b"\x01\x00" * 2400
    assert (reply.headers["x-audio-sample-rate"], reply.headers["x-audio-channels"]) == ("24000", "1")
    assert json.loads(seen[0].content) == {"text": "今天感觉怎么样？", "voice_id": "stella", "format": "pcm"}
    for bad in ({**body, "voice": "alloy"}, {**body, "response_format": "mp3"}, {**body, "input": " "}):
        assert client.post("/v1/audio/speech", json=bad, headers=DEVICE).status_code == 400
    answers["/v1/tools/tts"] = httpx.Response(503, json={})
    assert client.post("/v1/audio/speech", json=body, headers=DEVICE).status_code == 502


def test_installed_apps_get_a_news_card_in_exactly_three_parts():
    source = {"name": "示例医学网", "date": "2026-11-30", "url": "https://example.org/a"}
    five = ["一。", "二。", "三。", "四。", "五。"]
    assert three_sentences(five, source) == ["一。", "二。", "三。四。五。"]
    assert three_sentences(["一。", "二。"], source) == ["一。", "二。", "出处：示例医学网。"]
    assert three_sentences(["一。"], source) == ["一。", "出处：示例医学网。", "日期：2026-11-30。"]
    assert len(three_sentences(["一。"], None)) == 3


def test_a_device_without_a_key_on_the_server_gets_a_plain_refusal(client, monkeypatch):
    monkeypatch.setattr(CONFIG, "secret", lambda name: None)
    assert client.post("/v1/tools/search", json={"query": "天气"}, headers=DEVICE).status_code == 502
    with pytest.raises(Unavailable):
        deepseek_tools._key()


class Peer:
    """The private speech service as the relay sees it: live words while audio arrives, its own final text on stop."""

    def __init__(self):
        import asyncio

        self.sent, self.queue = [], asyncio.Queue()

    async def send(self, data):
        self.sent.append(data)
        if isinstance(data, bytes):
            return await self.queue.put(json.dumps({"type": "insert.replace", "session_id": "s-1", "text": "我想"}))
        kind = json.loads(data)["type"]
        if kind == "start":
            await self.queue.put(json.dumps({"type": "session.created", "session_id": "s-1"}))
            await self.queue.put(json.dumps({"type": "status", "session_id": "s-1", "status": "recording"}))
        elif kind == "stop":
            await self.queue.put(json.dumps({"type": "insert.done", "session_id": "s-1", "text": "本地结果"}))
            await self.queue.put(None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        frame = await self.queue.get()
        if frame is None:
            raise StopAsyncIteration
        return frame


def utterance(client, monkeypatch):
    from contextlib import asynccontextmanager

    peer = Peer()

    @asynccontextmanager
    async def connect(url, **options):
        yield peer

    monkeypatch.setattr(recognition, "connect", connect)
    with client.websocket_connect(recognition.PREFIX + "/realtime", headers=DEVICE) as phone:
        phone.send_text('{"type":"start","language":"zh-CN"}')
        assert phone.receive_json()["type"] == "session.created"
        assert phone.receive_json()["status"] == "recording"
        phone.send_bytes(pcm(1, 900))
        assert phone.receive_json()["type"] == "insert.replace"
        phone.send_text('{"type":"stop"}')
        return peer, phone.receive_json()


def test_the_call_gets_deepseeks_final_text_without_waiting_for_the_private_model(client, deepseek, monkeypatch):
    _, answers = deepseek
    answers["/v1/tools/asr"] = httpx.Response(200, json={"text": "我想提前去复查。"})
    peer, done = utterance(client, monkeypatch)
    assert done == {"type": "insert.done", "session_id": "s-1", "text": "我想提前去复查。"}
    assert '{"type":"stop"}' not in peer.sent and not recognition.active


def test_the_private_model_finishes_the_utterance_when_deepseek_cannot(client, deepseek, monkeypatch):
    _, answers = deepseek
    answers["/v1/tools/asr"] = httpx.Response(504, json={})
    peer, done = utterance(client, monkeypatch)
    assert done["text"] == "本地结果" and '{"type":"stop"}' in peer.sent
    monkeypatch.setenv("SUPERLINE_VOICE_FINAL", "local")
    answers["/v1/tools/asr"] = httpx.Response(200, json={"text": "不该用到"})
    peer, done = utterance(client, monkeypatch)
    assert done["text"] == "本地结果"


def tools(*names):
    return [{"type": "function", "function": {"name": name, "parameters": {"type": "object"}}} for name in names]


def test_a_request_is_told_apart_by_the_tools_it_offers_and_gets_its_accounts_setting(tmp_path, monkeypatch):
    from superline.proxy import policy

    monkeypatch.setattr(CONFIG, "home", tmp_path)
    chat, task = {"tools": tools("delegate_task", "ledger_query")}, {"tools": tools("phone_launch_app", "end_not_done")}
    assert [policy.kind(body) for body in (chat, task, {"messages": []}, {"tools": tools("web_navigate")})] == ["chat", "task", "helper", "task"]
    assert policy.effort("P1", task) is None  # no file: nothing changes
    policy.path().write_text(json.dumps({"default": {"helper": "none", "task": None},
                                         "accounts": {"P1": {"task": "none", "chat": "sometimes"}}}))
    assert policy.effort("P1", task) == "none" and policy.effort("P2", task) is None
    assert policy.effort("P2", {"messages": []}) == "none"
    assert policy.effort("P1", chat) is None  # an unknown value is not sent
    assert policy.effort("P1", {**task, "reasoning_effort": "high"}) is None  # the phone's own choice stands
    assert policy.effort("P1", {**task, "thinking": {"type": "enabled"}}) is None
    policy.path().write_text("not json")
    assert policy.effort("P1", task) is None


def test_bootstrap_tells_the_app_whether_its_account_sends_screenshots(client, tmp_path, monkeypatch):
    from superline.proxy import policy

    monkeypatch.setattr(CONFIG, "home", tmp_path)
    assert client.get("/app/v1/bootstrap", headers=DEVICE).json()["model"]["vision"] is True  # On without a file.
    policy.path().write_text(json.dumps({"default": {"vision": False}, "accounts": {"P000043": {"vision": True}}}))
    assert client.get("/app/v1/bootstrap", headers=DEVICE).json()["model"]["vision"] is True
    policy.path().write_text(json.dumps({"default": {"vision": True}, "accounts": {"P000043": {"vision": False}}}))
    assert client.get("/app/v1/bootstrap", headers=DEVICE).json()["model"]["vision"] is False
