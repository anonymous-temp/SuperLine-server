"""A second save made from one sentence must not leave a line that outlives its record (R29).

Seen on production, 2026-12-04: "我每天吃优甲乐 50 微克，还有我对头孢过敏" was saved as two lines. The platform wrote both
records under the first message, so the second save's pending line matched no record and stayed. The opening then held
"对头孢过敏" twice; after the person had it forgotten, the pending copy was still told back as remembered, and the
simulated person gave the app up.
"""
from superline.tools import memory, memory_items
from superline.tools import memory_mirror as mirror
from tests.s1_support import PATIENT, s1_home  # noqa: F401  (fixture)

SAID = "我每天早上空腹吃优甲乐50微克。还有我对头孢过敏。"


def line(line_id, text, message, pending=False):
    data = {"line_id": line_id, "text": text, "category": "about", "message_id": message,
            "created_at": "2026-11-18T08:00:00+08:00", "source": {"text": SAID, "date": "2026-11-18"}}
    return {**data, "pending": True} if pending else data


def texts(patient=PATIENT):
    return [item["text"] for item in memory_items.project(patient, mirror.state(patient)["snapshot"])]


def pull(result):
    mirror.finish_pull(PATIENT, mirror.state(PATIENT)["revision"], result)


def saved_twice(s1_home):  # noqa: F811
    """Both saves pending, then the platform's list: both records carry the first message."""
    mirror.change(PATIENT, line=line("mem:pending-m1", "每天早上空腹吃优甲乐 50 微克", "m1", pending=True))
    mirror.change(PATIENT, line=line("mem:pending-m2", "对头孢过敏", "m2", pending=True))
    records = [line("mem:nm_a", "每天早上空腹吃优甲乐 50 微克", "m1"), line("mem:nm_b", "对头孢过敏", "m1")]
    pull({"groups": {"about": records}})
    return records


def test_a_pending_line_whose_words_a_record_holds_is_that_record(s1_home):  # noqa: F811
    saved_twice(s1_home)
    assert sorted(texts()) == ["对头孢过敏", "每天早上空腹吃优甲乐 50 微克"]
    assert not any(item.get("pending") for item in mirror.active(mirror.state(PATIENT)["snapshot"]))


def test_a_pending_line_with_other_words_still_waits_for_its_record(s1_home):  # noqa: F811
    mirror.change(PATIENT, line=line("mem:pending-m3", "喜欢上午去医院", "m3", pending=True))
    pull({"groups": {"about": [line("mem:nm_a", "对头孢过敏", "m1")]}})
    assert sorted(texts()) == ["喜欢上午去医院", "对头孢过敏"]


def test_forgetting_a_line_takes_the_same_words_still_waiting_to_be_written(s1_home):  # noqa: F811
    mirror.change(PATIENT, line=line("mem:nm_b", "对头孢过敏", "m1"))
    mirror.change(PATIENT, line=line("mem:pending-m2", "对头孢 过敏", "m2", pending=True))
    mirror.change(PATIENT, line=line("mem:pending-m4", "喜欢上午去医院", "m4", pending=True))
    memory._move_line(PATIENT, {"line_id": "mem:nm_b", "restorable": True}, "mem:nm_b", forgetting=True)
    assert texts() == ["喜欢上午去医院"]
    # The record that may yet be written for the hidden save stays hidden.
    pull({"groups": {"about": [line("mem:nm_c", "对头孢过敏", "m2")]}, "forgotten": [line("mem:nm_b", "对头孢过敏", "m1")]})
    assert texts() == ["喜欢上午去医院"]


def test_a_record_missing_right_after_a_change_is_kept_for_one_pull(s1_home):  # noqa: F811
    saved_twice(s1_home)
    memory._move_line(PATIENT, {"line_id": "mem:nm_b", "restorable": True}, "mem:nm_b", forgetting=True)
    # The platform's list is empty for a moment after the forget: the other record is not lost with it.
    pull({"groups": {}, "forgotten": [line("mem:nm_b", "对头孢过敏", "m1")]})
    assert texts() == ["每天早上空腹吃优甲乐 50 微克"]
    # Still missing on the next pull: now it is gone. Present again: it is simply there.
    pull({"groups": {}, "forgotten": [line("mem:nm_b", "对头孢过敏", "m1")]})
    assert texts() == []
    pull({"groups": {"about": [line("mem:nm_a", "每天早上空腹吃优甲乐 50 微克", "m1")]}})
    assert texts() == ["每天早上空腹吃优甲乐 50 微克"]


def test_a_sentence_that_yielded_a_forgotten_line_is_not_told_with_its_other_lines(s1_home):  # noqa: F811
    saved_twice(s1_home)
    snapshot = mirror.state(PATIENT)["snapshot"]
    assert [memory._out_line(item, memory._withheld_sources(PATIENT, snapshot))["original"]
            for item in memory_items.project(PATIENT, snapshot)] == [SAID, SAID]
    memory._move_line(PATIENT, {"line_id": "mem:nm_b", "restorable": True}, "mem:nm_b", forgetting=True)
    snapshot = mirror.state(PATIENT)["snapshot"]
    kept = [memory._out_line(item, memory._withheld_sources(PATIENT, snapshot)) for item in memory_items.project(PATIENT, snapshot)]
    assert [(item["text"], item["original"]) for item in kept] == [("每天早上空腹吃优甲乐 50 微克", None)]


async def test_a_slow_list_does_not_put_back_a_forgotten_line(s1_home, monkeypatch):
    import asyncio
    from superline.tools.registry import ToolContext

    removed, kept = saved_twice(s1_home)
    started, released = asyncio.Event(), asyncio.Event()

    class Adapter:
        async def list(self, patient):
            started.set()
            await released.wait()
            return {"groups": {"about": [removed, kept]}}

    monkeypatch.setattr(memory, "_adapter", Adapter)
    pending = asyncio.create_task(memory.mem_list(ToolContext(PATIENT), {}))
    await started.wait()
    memory._move_line(PATIENT, {"line_id": removed["line_id"], "restorable": True}, removed["line_id"], forgetting=True)
    released.set()
    response = await pending

    assert response["data"]["total"] == 1
    assert texts() == [kept["text"]]
