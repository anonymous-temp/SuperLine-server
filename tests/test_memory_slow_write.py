"""A slow platform write completes once even after the tool returns saving."""
import asyncio
from time import monotonic

import httpx

from superline import bus
from superline.integrations.memory import PlatformAdapter
from superline.tools import memory, memory_mirror
from superline.tools.registry import ToolContext
from tests.c1_platform_test import FakePlatform, KEY
from tests.s1_support import s1_home


async def test_twenty_second_remember_returns_saving_in_three_seconds(monkeypatch, s1_home):
    platform = FakePlatform()
    patient = "P000043"

    async def slow(request):
        if request.url.path.endswith("/remember"):
            await asyncio.sleep(20)
            response = platform(request)
            platform.finish(patient)
            return response
        return platform(request)

    adapter = PlatformAdapter(base="https://platform.invalid", key=KEY, transport=httpx.MockTransport(slow))
    monkeypatch.setattr(memory, "_adapter", lambda: adapter)
    seen = []
    unsubscribe = bus.subscribe(lambda event: seen.append(event["kind"]))
    try:
        started = monotonic()
        reply = await asyncio.wait_for(memory.mem_remember(
            ToolContext(patient=patient, request_id="mem-test-0001"),
            {"text": "我喜欢听京剧", "category": "habit"}), timeout=3)
        assert monotonic() - started < 3
        assert reply["data"]["status"] == "saving" and "正在记下" in reply["say"]
        assert not platform.records[patient]
        pending = memory_mirror.active(memory_mirror.state(patient)["snapshot"])
        assert [(line["text"], line["saving"]) for line in pending] == [("我喜欢听京剧", True)]

        async with asyncio.timeout(20):
            while True:
                lines = memory_mirror.active(memory_mirror.state(patient)["snapshot"])
                if lines and not lines[0].get("pending"):
                    break
                await asyncio.sleep(0.05)
        assert [line["text"] for line in lines] == ["我喜欢听京剧"]
        assert len(platform.records[patient]) == 1 and seen.count("xiaoyin.memory_add") == 1
        assert sum(request.url.path.endswith("/remember") for request in platform.requests) == 1
    finally:
        unsubscribe()
        await memory.close_context_cache()
        await adapter.aclose()
