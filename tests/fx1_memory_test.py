"""FX1: forget and change a memory in the conversation, and remember everyday statements."""
import pytest

from superline.integrations import base
from superline.integrations import memory as M
from superline.integrations.base import Unavailable
from superline.tools import memory as T
from superline.tools.memory import ToolContext, ToolError


@pytest.fixture
def fake(monkeypatch):
    f = M.FakeAdapter()
    monkeypatch.setattr(base, "get_memory", lambda: f)
    T._CACHE.clear()
    return f


def ctx(patient, rid="req-fx1-000000001"):
    return ToolContext(patient=patient, request_id=rid)


async def seed(p, text, rid):
    r = await T.mem_remember(ctx(p, rid), {"text": text, "source_text": text})
    assert r["data"]["status"] == "remembered"
    return r["data"]["line_id"]


async def visible(p):
    T._CACHE.clear()  # a new session reads again
    lines = (await T.mem_list(ctx(p), {}))["data"]["groups"]
    return [ln["text"] for group in lines.values() for ln in group]


async def test_forget_by_described_content_hides_it_everywhere(fake):
    p = "PT-fx1-forget"
    await seed(p, "复诊陪同人称呼是哥哥", "req-fx1-seed-001")
    await seed(p, "早上习惯喝温水", "req-fx1-seed-002")
    r = await T.mem_forget(ctx(p, "req-fx1-forget-01"), {"text": "我的复诊陪同人称呼"})
    assert r["data"]["status"] == "forgotten" and r["data"]["text"] == "复诊陪同人称呼是哥哥"
    assert r["data"]["original"] == "复诊陪同人称呼是哥哥"
    assert await visible(p) == ["早上习惯喝温水"]
    recall = await T.mem_recall(ctx(p), {"query": "复诊陪同人称呼"})
    assert "哥哥" not in str(recall)
    opened = await T.mem_open(ctx(p), {})
    assert "哥哥" not in str(opened)


async def test_forget_with_several_close_matches_asks_and_forgets_nothing(fake):
    p = "PT-fx1-ambig"
    await seed(p, "复诊时间偏好是周一下午", "req-fx1-seed-011")
    await seed(p, "复查时间偏好是周三上午", "req-fx1-seed-012")
    r = await T.mem_forget(ctx(p, "req-fx1-forget-11"), {"text": "时间偏好"})
    assert r["data"]["status"] == "ambiguous" and len(r["data"]["candidates"]) == 2
    assert "哪一条" in r["say"]
    assert len(await visible(p)) == 2
    chosen = r["data"]["candidates"][0]["line_id"]
    done = await T.mem_forget(ctx(p, "req-fx1-forget-12"), {"line_id": chosen})
    assert done["data"]["status"] == "forgotten"
    assert len(await visible(p)) == 1


async def test_forget_nothing_matching_is_not_found_and_changes_nothing(fake):
    p = "PT-fx1-none"
    await seed(p, "早上习惯喝温水", "req-fx1-seed-021")
    with pytest.raises(ToolError) as e:
        await T.mem_forget(ctx(p, "req-fx1-forget-21"), {"text": "宠物的名字"})
    assert e.value.code == "not_found"
    assert await visible(p) == ["早上习惯喝温水"]


async def test_update_replaces_value_in_place_and_a_new_session_reads_the_new_value(fake):
    p = "PT-fx1-update"
    await seed(p, "复查偏好的时间是周一下午", "req-fx1-seed-031")
    r = await T.mem_update(ctx(p, "req-fx1-update-31"), {
        "text": "复查偏好的时间", "old_value": "周一下午", "new_value": "周三上午",
        "new_text": "复查偏好的时间是周三上午"})
    assert r["data"]["status"] == "updated" and r["data"]["text"] == "复查偏好的时间是周三上午"
    assert await visible(p) == ["复查偏好的时间是周三上午"]
    recall = await T.mem_recall(ctx(p), {"query": "复查偏好的时间"})
    assert [i["text"] for i in recall["data"]["items"]] == ["复查偏好的时间是周三上午"]
    assert "周一下午" not in str(await T.mem_open(ctx(p), {}))


async def test_update_without_old_value_uses_the_new_statement(fake):
    p = "PT-fx1-update2"
    await seed(p, "复查偏好的时间是周一下午", "req-fx1-seed-041")
    r = await T.mem_update(ctx(p, "req-fx1-update-41"), {
        "text": "复查偏好的时间", "new_value": "周三上午"})
    assert r["data"]["status"] == "updated"
    assert await visible(p) == ["复查偏好的时间是周三上午"]


async def test_update_that_cannot_write_leaves_the_old_line(fake, monkeypatch):
    p = "PT-fx1-atomic"
    await seed(p, "复查偏好的时间是周一下午", "req-fx1-seed-051")

    async def broken(*a, **k):
        raise Unavailable("down")
    monkeypatch.setattr(fake, "remember", broken)
    with pytest.raises(ToolError):
        await T.mem_update(ctx(p, "req-fx1-update-51"), {
            "text": "复查偏好的时间", "old_value": "周一下午", "new_value": "周三上午"})
    assert await visible(p) == ["复查偏好的时间是周一下午"]


async def test_update_with_several_matches_asks_and_changes_nothing(fake):
    p = "PT-fx1-update3"
    await seed(p, "复诊时间偏好是周一下午", "req-fx1-seed-061")
    await seed(p, "复查时间偏好是周三上午", "req-fx1-seed-062")
    r = await T.mem_update(ctx(p, "req-fx1-update-61"), {"text": "时间偏好", "new_value": "周五"})
    assert r["data"]["status"] == "ambiguous"
    assert sorted(await visible(p)) == sorted(["复诊时间偏好是周一下午", "复查时间偏好是周三上午"])


async def test_update_refuses_a_ledger_fact_and_keeps_the_old_line(fake):
    p = "PT-fx1-update4"
    await seed(p, "复查偏好的时间是周一下午", "req-fx1-seed-071")
    with pytest.raises(ToolError):
        await T.mem_update(ctx(p, "req-fx1-update-71"), {
            "text": "复查偏好的时间", "new_text": "每天吃 50mg 比卡鲁胺"})
    assert await visible(p) == ["复查偏好的时间是周一下午"]


async def test_update_retry_with_same_request_id_does_not_write_twice(fake):
    p = "PT-fx1-update5"
    await seed(p, "复查偏好的时间是周一下午", "req-fx1-seed-081")
    args = {"text": "复查偏好的时间", "new_value": "周三上午"}
    await T.mem_update(ctx(p, "req-fx1-update-81"), args)
    again = await T.mem_update(ctx(p, "req-fx1-update-82"), args)
    assert again["data"]["status"] in {"unchanged", "updated"}
    assert await visible(p) == ["复查偏好的时间是周三上午"]


@pytest.mark.parametrize("said", [
    "Last summer I did a solo trip to Europe.",
    "I took Lola to the vet last week and paid fifty dollars.",
    "My fast walking group meets in the past hour of the day.",
    "We went on an alternative route to the lake.",
    "I keep my old sneakers in a shoe rack in my closet.",
    "我的鞋放在门口的鞋柜里",
    "带小狗去看病花了75元",
])
def test_everyday_statements_are_not_taken_for_ledger_facts(said):
    assert not M.looks_like_ledger_fact(said)
    turn = [{"role": "user", "text": said, "ts": "2026-11-20T09:00:00+08:00"}]
    assert M.patient_messages(turn) == turn


@pytest.mark.parametrize("said", ["PSA 0.05", "我的ALT偏高", "AST 30 U/L", "今天吃了50mg比卡鲁胺", "ICIQ 量表"])
def test_real_ledger_facts_are_still_refused(said):
    assert M.looks_like_ledger_fact(said)


def test_a_memory_command_turn_is_not_learned_from():
    turn = [{"role": "user", "text": "不要再保留我的复诊陪同人称呼。", "ts": "t", "action": "memory"}]
    assert M.patient_messages(turn) == []


def test_turn_validation_keeps_the_memory_action_tag():
    from superline.appapi import _validate_turn
    _, turn = _validate_turn({"request_id": "req-fx1-turn-0001", "action": "memory",
                              "turn": [{"role": "user", "text": "忘掉这个", "ts": "t"}]})
    assert turn[0]["action"] == "memory"
