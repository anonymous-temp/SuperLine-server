"""A remember that times out on a slow platform is reported as 'saving' (not failure) and completes in the background."""
import asyncio

import pytest

from superline import bus
from superline.tools import memory


class SlowThenFast:
    def __init__(self):
        self.calls = 0

    async def remember(self, patient, text, category, source_text, request_id=None, **kw):
        self.calls += 1
        if self.calls == 1:
            await asyncio.sleep(1.0)
        return {"line_id": "mem:abc", "category": category or "habit", "pending": True}


@pytest.mark.asyncio
async def test_slow_remember_reports_saving_then_publishes(monkeypatch):
    fake = SlowThenFast()
    monkeypatch.setattr(memory, "_adapter", lambda: fake)
    monkeypatch.setattr(memory, "WRITE_TIMEOUT", 0.2)
    monkeypatch.setattr(memory, "SAVE_RETRY_EVERY", 0.05)
    monkeypatch.setattr(memory, "check_remember_text", lambda *a, **k: None)
    seen = []
    unsub = bus.subscribe(lambda e: seen.append(e["kind"]))
    try:
        r = await memory.remember_line("P000043", "以后复诊都约周四上午", "habit", "以后复诊都约周四上午，记住", request_id="mem-test-0001")
        assert r.get("saving") is True and r["line_id"].startswith("mem:pending-")
        for _ in range(40):
            if "xiaoyin.memory_add" in seen:
                break
            await asyncio.sleep(0.05)
        assert "xiaoyin.memory_add" in seen and fake.calls >= 2
    finally:
        unsub()
