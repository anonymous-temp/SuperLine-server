"""FX5: a write acknowledged with "正在记" and then refused by the platform is reported in the conversation."""
import asyncio

import httpx

from superline.appapi import store
from superline.integrations.memory import PlatformAdapter
from superline.tools import memory, memory_mirror
from superline.tools.registry import ToolContext
from tests.c1_platform_test import FakePlatform, KEY
from tests.s1_support import s1_home


async def _refused_after_receipt(monkeypatch, patient, request_id, text, refuse):
    platform = FakePlatform()

    async def handler(request):
        if request.url.path.endswith("/remember"):
            await asyncio.sleep(0.4)
            return refuse(request)
        return platform(request)

    adapter = PlatformAdapter(base="https://platform.invalid", key=KEY, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(memory, "_adapter", lambda: adapter)
    monkeypatch.setattr(memory, "REMEMBER_ACK_TIMEOUT", 0.05)
    try:
        reply = await memory.mem_remember(ToolContext(patient=patient, request_id=request_id), {"text": text, "category": "habit"})
        assert reply["data"]["status"] == "saving" and "正在记" in reply["say"]
        async with asyncio.timeout(5):
            while not store.inbox(patient, 0):
                await asyncio.sleep(0.05)
        return store.inbox(patient, 0)
    finally:
        await memory.close_context_cache()
        await adapter.aclose()


async def test_sensitive_looking_text_refused_after_receipt_is_told_to_the_patient(monkeypatch, s1_home):
    patient = "P000043"
    messages = await _refused_after_receipt(
        monkeypatch, patient, "mem-fx5-0001", "客厅的隔离测试值是 110101199001011234",
        lambda request: httpx.Response(400, json={"error": "refused", "code": "memory_content_refused"}))
    assert [m["speak"] for m in messages] == ["刚才那条没记上：系统觉得它像敏感号码。要换个说法再记吗？"]
    assert messages[0]["kind"] == "task_receipt" and not messages[0]["prompt_hint"]
    # The saving line is gone from the memory page: nothing shows as remembered.
    assert memory_mirror.active(memory_mirror.state(patient)["snapshot"]) == []


async def test_other_refusals_are_also_told_and_a_good_write_is_not(monkeypatch, s1_home):
    patient = "P000044"
    messages = await _refused_after_receipt(
        monkeypatch, patient, "mem-fx5-0002", "我早上喜欢散步",
        lambda request: httpx.Response(400, json={"error": "bad", "code": "agent_memory_payload_invalid"}))
    assert [m["speak"] for m in messages] == ["刚才那条没记上。要换个说法再记一次吗？"]
    assert memory_mirror.active(memory_mirror.state(patient)["snapshot"]) == []


async def test_notice_wording_and_no_notice_for_a_remembered_line():
    from superline.integrations.base import Unavailable
    from superline.integrations.memory import MemoryRejected
    assert memory._unsaved_notice(MemoryRejected("memory_content_refused", "x")) == memory.UNSAVED_REFUSED
    assert memory._unsaved_notice(Unavailable("down")) == memory.UNSAVED_UNAVAILABLE
    assert memory._unsaved_notice(RuntimeError("x")) == memory.UNSAVED_OTHER
    for text in (memory.UNSAVED_REFUSED, memory.UNSAVED_UNAVAILABLE, memory.UNSAVED_OTHER):
        assert len(text) <= 120 and not any(w in text for w in ("\u5c9b", "\u6f14\u793a", "\u6a21\u62df"))
