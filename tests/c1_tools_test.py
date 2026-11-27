"""C1: handlers, bus events, in-process views and the fake adapter."""
import pytest

from superline import bus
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


def ctx(patient, rid="req-0000000001"):
    return ToolContext(patient=patient, request_id=rid)


def events(kind, patient):
    return [e for e in bus.recent(500) if e["kind"] == kind and e["target"]["id"] == patient]


async def test_remember_list_forget_restore_flow_with_events(fake):
    p = "PT-flow"
    r = await T.mem_remember(ctx(p, "req-flow-00000001"), {"text": "他习惯早上喝温水", "category": "habit", "source_text": "我早上习惯喝温水"})
    assert r["data"]["status"] == "remembered" and r["data"]["category"] == "habit"
    ev = events("xiaoyin.memory_add", p)[-1]
    assert ev["source"] == "app" and ev["actor"] == {"type": "xiaoyin", "id": "xiaoyin"}
    assert ev["data"]["category"] == "habit" and len(ev["data"]["text_preview"]) <= 24 and ev["text"]
    lst = await T.mem_list(ctx(p), {})
    (line,) = lst["data"]["groups"]["habit"]
    assert line["original"] == "我早上喝温水" or line["original"] == "我早上习惯喝温水"
    assert line["date"] and lst["data"]["labels"]["habit"] == "我的习惯"
    f = await T.mem_forget(ctx(p, "req-flow-00000002"), {"line_id": line["line_id"]})
    assert f["data"]["restorable"] and events("xiaoyin.memory_forget", p)[-1]["data"]["line_id"] == line["line_id"]
    assert (await T.mem_list(ctx(p), {}))["data"]["total"] == 0
    view = await T.memory_view(p)
    assert [(x["status"], x["restorable"]) for x in view["groups"]["habit"]] == [("forgotten", True)]
    await T.restore_line(p, line["line_id"])
    view = await T.memory_view(p)
    assert [(x["status"], x["text"]) for x in view["groups"]["habit"]] == [("active", line["text"])]
    assert view["total"] == 1


async def test_remember_honors_model_category_and_address(fake):
    patient = "P400010"
    text = "我习惯按医嘱查看药品毫克数"
    result = await T.mem_remember(ctx(patient), {"text": text, "category": "doing", "address_as": "小陈"})
    assert result["data"]["category"] == "doing"
    opened = (await T.mem_open(ctx(patient), {}))["data"]
    assert opened["address_as"] == "小陈"
    assert opened["doing"] == [text] and opened["habits"] == []


async def test_recall_and_open(fake):
    p = "PT-rec"
    assert (await T.mem_open(ctx(p), {}))["data"]["about"] == []
    await T.mem_remember(ctx(p, "req-rec-000000001"), {"text": "他爱喝绿茶", "category": "habit"})
    r = await T.mem_recall(ctx(p), {"query": "绿茶", "limit": 5})
    assert r["data"]["count"] == 1 and "绿茶" in r["data"]["items"][0]["text"]
    await T._pull_task(p, T.mirror.state(p), force=True)
    assert (await T.mem_recall(ctx(p), {"query": "zzz"}))["data"]["items"] == []
    opened = await T.mem_open(ctx(p), {})
    assert opened["data"]["habits"] and opened["as_of"]


async def test_argument_errors(fake):
    with pytest.raises(ToolError) as e:
        await T.mem_remember(ctx("PT-e"), {"text": " "})
    assert e.value.code == "invalid_argument"
    with pytest.raises(ToolError):
        await T.mem_remember(ctx("PT-e"), {"text": "x", "category": "bogus"})
    with pytest.raises(ToolError):
        await T.mem_forget(ctx("PT-e"), {})
    with pytest.raises(ToolError) as e:
        await T.mem_forget(ctx("PT-e"), {"line_id": "mem:nm_nope"})
    assert e.value.code == "not_found"
    with pytest.raises(ToolError):
        await T.mem_recall(ctx("PT-e"), {"query": ""})


@pytest.mark.parametrize("name,args", [("mem_open", {}), ("mem_list", {}), ("mem_recall", {"query": "x"}),
                                       ("mem_remember", {"text": "他喜欢散步"}), ("mem_forget", {"text": "散步"})])
async def test_unavailable_maps_to_chinese_message(monkeypatch, name, args):
    class Down:
        async def _boom(self, *a, **k):
            raise Unavailable("down")
        open_context = list = recall = remember = forget = restore = submit_turn = overview = _boom
    monkeypatch.setattr(base, "get_memory", lambda: Down())
    if name in ("mem_open", "mem_recall"):
        reply = await T.HANDLERS[name](ctx("PT-d"), args)
        assert reply.get("warnings") or reply["data"]["syncing"]
        await T.close_context_cache()
        return
    with pytest.raises(ToolError) as e:
        await T.HANDLERS[name](ctx("PT-d"), args)
    assert e.value.code == "unavailable" and "等会儿再试" in e.value.message


async def test_submit_turn_for_keeps_only_patient_words(fake):
    p = "PT-turn"
    turn = [{"role": "user", "text": "我不吃辣", "ts": "2026-11-18T09:00:00+08:00"},
            {"role": "assistant", "text": "好的，记住了", "ts": "2026-11-18T09:00:03+08:00"},
            {"role": "user", "text": "PSA 0.05", "ts": "2026-11-18T09:00:10+08:00"}]
    r = await T.submit_turn_for(p, turn)
    assert r["accepted"] and r["kept"] == 2 and r["dropped"] == 0
    lines = (await fake.list(p))["groups"]
    assert {ln["text"] for v in lines.values() for ln in v} == {"我不吃辣", "PSA 0.05"}
    r2 = await T.submit_turn_for(p, [{"role": "assistant", "text": "你好", "ts": "t"}])
    assert r2["accepted"] is False and r2["reason"] == "no_patient_words"


async def test_orbit_view_has_categories_and_dates_only(fake):
    p = "PT-orb"
    await T.mem_remember(ctx(p, "req-orb-000000001"), {"text": "他打算下周复查", "category": "doing"})
    await T.mem_remember(ctx(p, "req-orb-000000002"), {"text": "他住在临江", "category": "about"})
    o = await T.orbit_view(p)
    assert o["counts"] == {"about": 1, "habit": 0, "doing": 1}
    assert all(set(x) == {"line_id", "category", "created_at"} for x in o["lines"])



# ---- fake adapter behaviour

async def test_fake_async_pending_to_completed():
    f = M.FakeAdapter(delay_s=5)
    r = await f.remember("F1", "他喜欢散步", None, None, request_id="req-fake-0000001")
    assert r["pending"] and r["state"] == "pending"
    assert (await f.list("F1"))["groups"]["habit"] == []
    with pytest.raises(M.MemoryRejected):
        await f.forget("F1", "mem:nm_fake000001", None)       # real id not visible before completion
    f.tick(5)
    again = await f.remember("F1", "他喜欢散步", None, None, request_id="req-fake-0000001")
    assert again["state"] == "completed" and again["line_id"] == r["line_id"]
    assert len([ln for v in (await f.list("F1"))["groups"].values() for ln in v]) == 1


async def test_fake_forget_by_pending_id_text_restore_and_subject_rule():
    f = M.FakeAdapter()
    r = await f.remember("F2", "他每天喝一杯温水", "habit", None, request_id="req-fake-0000002")
    out = await f.forget("F2", None, "他每天喝一杯温水")
    assert out["restorable"]
    assert (await f.list("F2"))["forgotten"][0]["restorable"]
    await f.restore("F2", out["line_id"])
    assert (await f.forget("F2", r["line_id"], None))["restorable"]
    assert (await f.forget("F2", r["line_id"], None)).get("already")
    with pytest.raises(M.MemoryRejected):
        await f.list("")
    ov = await f.overview("F2")
    assert ov["total"] == 0 and ov["forgotten"] == 1


async def test_fake_and_platform_agree_on_list_shape():
    f = M.FakeAdapter()
    await f.remember("F3", "他住在临江", "about", "我住在临江", request_id="req-fake-0000003")
    ln = (await f.list("F3"))["groups"]["about"][0]
    assert set(ln) >= {"line_id", "text", "category", "created_at", "source"} and set(ln["source"]) == {"date", "text"}


def test_memory_sources_table_roundtrip():
    M.save_source("PT-src", "m-1", "s-1", "我不吃辣", "2026-11-18T09:00:00+08:00", "habit")
    assert M.load_source("PT-src", "m-1")["text"] == "我不吃辣"
    assert M.load_source("PT-src", "nope") is None
