"""FX6A: forget/change finds the line the patient described, pending lines included; stored text stays clean."""
import pytest

from superline.integrations import base
from superline.integrations import memory as M
from superline.tools import memory as T
from superline.tools import memory_match
from superline.tools.memory import ToolContext, ToolError


@pytest.fixture
def fake(monkeypatch):
    f = M.FakeAdapter()
    monkeypatch.setattr(base, "get_memory", lambda: f)
    T._CACHE.clear()
    return f


def ctx(patient, rid="req-fx6a-0000001"):
    return ToolContext(patient=patient, request_id=rid)


async def seed(p, text, rid, source=None):
    r = await T.mem_remember(ctx(p, rid), {"text": text, "source_text": source or text})
    assert r["data"]["status"] == "remembered"
    return r["data"]["line_id"]


async def visible(p):
    T._CACHE.clear()
    groups = (await T.mem_list(ctx(p), {}))["data"]["groups"]
    return [ln["text"] for group in groups.values() for ln in group]


# --- the exact words from the real-phone walk -------------------------------------------------

async def test_change_follow_up_preference_found_by_a_loose_description(fake):
    p = "PT-fx6a-upd"
    await seed(p, "以后复查都约周一下午", "req-fx6a-seed-001")
    await seed(p, "我的复诊陪同人是我哥哥", "req-fx6a-seed-002")
    r = await T.mem_update(ctx(p, "req-fx6a-upd-001"), {"text": "复查偏好", "new_text": "以后复查都约周三上午"})
    assert r["data"]["status"] == "updated", r
    assert sorted(await visible(p)) == sorted(["以后复查都约周三上午", "我的复诊陪同人是我哥哥"])


async def test_forget_companion_called_by_another_wording(fake):
    p = "PT-fx6a-fgt"
    await seed(p, "以后复查都约周一下午", "req-fx6a-seed-011")
    await seed(p, "我的复诊陪同人是我哥哥", "req-fx6a-seed-012")
    r = await T.mem_forget(ctx(p, "req-fx6a-fgt-011"), {"text": "我的陪同人称呼"})
    assert r["data"]["status"] == "forgotten" and "哥哥" in r["data"]["text"]
    assert await visible(p) == ["以后复查都约周一下午"]


@pytest.mark.parametrize("said", ["复查偏好", "我的复查偏好", "复查约的时间", "约周一下午那条"])
async def test_paraphrases_reach_the_preference_line(fake, said):
    p = "PT-fx6a-par-" + str(abs(hash(said)) % 10**6)
    await seed(p, "以后复查都约周一下午", "req-fx6a-seed-021")
    await seed(p, "我的复诊陪同人是我哥哥", "req-fx6a-seed-022")
    found, confident = T._resolve_lines(p, None, said)
    assert [x["text"] for x in found] == ["以后复查都约周一下午"] and confident, said


@pytest.mark.parametrize("said", ["宠物的名字", "我的血型", "孙女的生日"])
async def test_a_thing_never_remembered_is_not_found(fake, said):
    p = "PT-fx6a-none-" + str(abs(hash(said)) % 10**6)
    await seed(p, "以后复查都约周一下午", "req-fx6a-seed-031")
    await seed(p, "我的复诊陪同人是我哥哥", "req-fx6a-seed-032")
    with pytest.raises(ToolError) as e:
        await T.mem_forget(ctx(p, "req-fx6a-fgt-031"), {"text": said})
    assert e.value.code == "not_found"
    with pytest.raises(ToolError):
        await T.mem_update(ctx(p, "req-fx6a-upd-031"), {"text": said, "new_text": "别的"})
    assert len(await visible(p)) == 2


async def test_two_close_lines_are_listed_not_guessed(fake):
    p = "PT-fx6a-two"
    await seed(p, "复查都约周一下午", "req-fx6a-seed-041")
    await seed(p, "抽血都约早上第一个号", "req-fx6a-seed-042")
    await seed(p, "复查前一天要空腹", "req-fx6a-seed-043")
    r = await T.mem_forget(ctx(p, "req-fx6a-fgt-041"), {"text": "复查时间"})
    assert r["data"]["status"] == "ambiguous"
    texts = {c["text"] for c in r["data"]["candidates"]}
    assert texts == {"复查都约周一下午", "复查前一天要空腹"}
    assert len(await visible(p)) == 3


# --- a line the platform has not finished writing is still his memory ----------------------------

async def test_a_line_still_pending_can_be_changed_and_forgotten(monkeypatch):
    f = M.FakeAdapter(delay_s=600)          # the platform only shows it after 10 minutes
    monkeypatch.setattr(base, "get_memory", lambda: f)
    T._CACHE.clear()
    p = "PT-fx6a-pend"
    r = await T.mem_remember(ctx(p, "req-fx6a-pend-001"), {"text": "我的复诊陪同人是我哥哥"})
    assert r["data"]["pending"] is True
    gone = await T.mem_forget(ctx(p, "req-fx6a-pend-002"), {"text": "陪同人称呼"})
    assert gone["data"]["status"] == "forgotten"
    f.tick(1200)
    T._CACHE.clear()
    from superline.tools import memory_mirror as mirror
    await T.patient_snapshot(p)
    assert await visible(p) == []
    assert "哥哥" not in str(await T.mem_open(ctx(p), {}))


async def test_receipts_repeat_what_was_remembered(fake):
    p = "PT-fx6a-say"
    r = await T.mem_remember(ctx(p, "req-fx6a-say-001"), {"text": "以后复查都约周一下午"})
    assert "以后复查都约周一下午" in r["say"] and r["say"].startswith("记下了")
    assert "我的记忆" not in r["say"]
    u = await T.mem_update(ctx(p, "req-fx6a-say-002"), {"text": "复查", "new_text": "以后复查都约周三上午"})
    assert "周三上午" in u["say"] and "改好了" in u["say"]
    f = await T.mem_forget(ctx(p, "req-fx6a-say-003"), {"text": "复查"})
    assert f["say"] == "好，忘掉了。"   # never echo what he asked to forget


# --- scoring unit -----------------------------------------------------------------------------

def test_similarity_orders_the_right_line_first():
    mine = memory_match.similarity("复查偏好", "以后复查都约周一下午")
    other = memory_match.similarity("复查偏好", "我的复诊陪同人是我哥哥")
    assert mine >= memory_match.FLOOR and mine - other > memory_match.MARGIN


async def test_forgetting_a_line_the_platform_cannot_find_yet_hides_it_for_good(monkeypatch):
    f = M.FakeAdapter(delay_s=600)
    real_forget = f.forget

    async def forget(subject, line_id, text):
        if line_id and "pending-" in line_id:
            raise M.MemoryRejected("not_found", "no such memory line (it may not be written yet)", 404)
        return await real_forget(subject, line_id, text)
    monkeypatch.setattr(f, "forget", forget)
    monkeypatch.setattr(base, "get_memory", lambda: f)
    T._CACHE.clear()
    p = "PT-fx6a-tomb"
    await T.mem_remember(ctx(p, "req-fx6a-tomb-001"), {"text": "我的复诊陪同人是我哥哥"})
    r = await T.mem_forget(ctx(p, "req-fx6a-tomb-002"), {"text": "陪同人"})
    assert r["data"]["status"] == "forgotten"
    assert await visible(p) == []
    f.tick(1200)                          # the platform finally writes it
    await T.patient_snapshot(p, poll=None)
    T._CACHE.clear()
    from superline.tools import memory_items
    from superline.tools import memory_mirror as mirror
    mirror.finish_pull(p, mirror.state(p)["revision"], await f.list(p))
    assert memory_items.project(p, mirror.state(p)["snapshot"]) == []


async def test_change_only_the_day_keeps_the_rest_of_his_sentence(fake):
    p = "PT-fx6a-swap"
    await seed(p, "以后复查都约周一下午", "req-fx6a-seed-091")
    r = await T.mem_update(ctx(p, "req-fx6a-swap-001"), {"text": "复查偏好", "new_value": "周三上午"})
    assert r["data"]["status"] == "updated" and r["data"]["text"] == "以后复查都约周三上午"
    assert await visible(p) == ["以后复查都约周三上午"]
