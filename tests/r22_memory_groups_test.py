"""A long memory is grouped in one view: batches go to the model side by side."""
import json

from superline.integrations import frontier
from superline.tools import memory_groups


async def test_long_memory_is_grouped_in_one_view(tmp_db, monkeypatch):
    calls = []

    async def fake_chat(messages, max_tokens=400):
        lines = messages[1]["content"].splitlines()
        calls.append(len(lines))
        groups = ["health" if "血压" in line else "family" for line in lines]
        # The model sometimes wraps each name in an object.
        return json.dumps(groups if len(lines) == 40 else [{"group": g} for g in groups], ensure_ascii=False)

    monkeypatch.setattr(frontier, "llm_chat", fake_chat)
    items = [{"text": f"第{n}条：{'血压' if n % 2 else '女儿'}"} for n in range(95)]
    out = await memory_groups.assign("P400777", items)
    assert sorted(calls) == [15, 40, 40]
    assert {item["group"] for item in out} == {"health", "family"}
    calls.clear()
    await memory_groups.assign("P400777", items)
    assert calls == []  # Cached by text.


def test_recorded_appointments_are_upcoming_tasks_on_the_trajectory_page(tmp_db):
    from datetime import date, datetime
    from superline import pages
    from superline.tools import appointments

    appointments.record("P400778", {"date": "2026-12-17", "time": "07:40", "place": "临江医院医技楼", "department": "放射科",
                                    "purpose": "胸腹部增强 CT，同时抽血查 CEA、CYFRA21-1、NSE、血常规和肝肾功能", "request_id": "r22-appt-0001"})
    (task,) = pages.appointment_tasks("P400778", datetime(2026, 11, 29, 20, 0))
    assert task["kind"] == "clinic" and not task["done"] and task["date"] == "2026-12-17" and task["time"] == "07:40"
    assert task["label"].endswith("…") and len(task["label"]) == 30 and "放射科" in task["detail"]
    assert pages.appointment_tasks("P400778", datetime(2026, 12, 18, 8, 0)) == []


async def test_helper_model_calls_turn_thinking_off(monkeypatch, tmp_path):
    """deepseek-flash reasons by default and then returns no answer within the helper's token budget."""
    import httpx
    from superline.config import CONFIG

    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "[\"health\"]"}}]})

    monkeypatch.setattr(frontier, "_llm_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(CONFIG, "secret", lambda name: "test-key")
    assert await frontier.llm_chat([{"role": "user", "content": "x"}]) == "[\"health\"]"
    assert seen[0]["thinking"] == {"type": "disabled"}
