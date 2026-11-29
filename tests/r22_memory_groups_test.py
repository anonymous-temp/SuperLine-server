"""A long memory is grouped in one view: batches go to the model side by side."""
import json

from superline.integrations import frontier
from superline.tools import memory_groups


async def test_long_memory_is_grouped_in_one_view(tmp_db, monkeypatch):
    calls = []

    async def fake_chat(messages, max_tokens=400):
        lines = messages[1]["content"].splitlines()
        calls.append(len(lines))
        return json.dumps(["health" if "血压" in line else "family" for line in lines], ensure_ascii=False)

    monkeypatch.setattr(frontier, "llm_chat", fake_chat)
    items = [{"text": f"第{n}条：{'血压' if n % 2 else '女儿'}"} for n in range(95)]
    out = await memory_groups.assign("P400777", items)
    assert sorted(calls) == [15, 40, 40]
    assert {item["group"] for item in out} == {"health", "family"}
    calls.clear()
    await memory_groups.assign("P400777", items)
    assert calls == []  # Cached by text.
