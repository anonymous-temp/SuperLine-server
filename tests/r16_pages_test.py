import asyncio
import json

import httpx
import pytest

from superline import clock, db
from superline.integrations import frontier
from superline.integrations.trials_v2 import visual
from superline.tools import memory_groups

SOURCE = "单中心回顾性研究纳入110例患者。24小时尿垫试验中位相对减少分别为78.4%和75.6%。"


def test_validate_facts_keeps_only_numbers_the_source_states():
    raw = {"kind": "新发表", "design": "回顾性", "n": 110, "figures": [
        {"label": "尿垫试验中位减少", "unit": "%", "values": [{"name": "电刺激", "value": "78.4"}, {"name": "不加", "value": "75.6%"}]},
        {"label": "编造", "unit": "%", "values": [{"name": "甲", "value": "99.9"}]},
        {"label": "一半编造", "unit": "%", "values": [{"name": "甲", "value": "78.4"}, {"name": "乙", "value": "12.3"}]}]}
    facts = frontier.validate_facts(raw, SOURCE)
    assert facts["kind"] == "新发表" and facts["design"] == "回顾性" and facts["n"] == 110
    assert [f["label"] for f in facts["figures"]] == ["尿垫试验中位减少"]
    assert [v["value"] for v in facts["figures"][0]["values"]] == [78.4, 75.6]


def test_validate_facts_drops_unknown_kind_and_unproven_n():
    assert frontier.validate_facts({"kind": "大新闻", "design": "随便", "n": 999}, SOURCE) == {}
    assert frontier.validate_facts("not an object", SOURCE) == {}
    assert "n" not in frontier.validate_facts({"n": 11}, SOURCE)


def test_ensure_facts_asks_once_and_caches(tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append(1)
        out = json.dumps({"kind": "新发表", "n": 110, "figures": []}, ensure_ascii=False)
        return httpx.Response(200, json={"choices": [{"message": {"content": out}}]})

    clock.init("2026-11-18T08:00:00+08:00")
    frontier.set_llm_transport(httpx.MockTransport(handler))
    try:
        item = {"item_id": "fr:t1", "title": "标题", "summary": SOURCE, "url": "", "source": "x",
                "published_at": clock.real.iso(), "topics": [], "tags": [], "language": "zh"}
        frontier.upsert_items([item])
        first = asyncio.run(frontier.ensure_facts(item))
        second = asyncio.run(frontier.ensure_facts(item))
    finally:
        frontier.set_llm_transport(None)
    assert first == second == {"kind": "新发表", "n": 110} and len(calls) == 1


def test_memory_groups_are_classified_once_and_fall_back_to_other():
    clock.init("2026-11-18T08:00:00+08:00")
    items = [{"text": "对海鲜过敏"}, {"text": "喜欢听戏"}]
    seen = []

    def handler(request):
        seen.append(1)
        return httpx.Response(200, json={"choices": [{"message": {"content": '["health","habit"]'}}]})

    frontier.set_llm_transport(httpx.MockTransport(handler))
    try:
        got = asyncio.run(memory_groups.assign("P000043", [dict(i) for i in items]))
        again = asyncio.run(memory_groups.assign("P000043", [dict(i) for i in items]))
    finally:
        frontier.set_llm_transport(None)
    assert [i["group"] for i in got] == ["health", "habit"] == [i["group"] for i in again] and len(seen) == 1
    # a model failure leaves new lines on "other" without caching it
    broken = asyncio.run(memory_groups.assign("P000043", [{"text": "新的一条"}]))
    assert broken[0]["group"] == "other"


def test_trial_visual_counts_and_sites():
    card = {"design": {"randomized": True, "masking": "开放标签", "multicenter": True},
            "sites": [{"name": "A", "city": "Beijing", "status": "NOT_YET_RECRUITING"},
                      {"name": "B", "city": "Hefei", "status": "RECRUITING"}],
            "eligibility": {"inclusion": ["x", "y"], "exclusion": ["z"]},
            "assessment": [{"kind": "inclusion", "text": "x", "effect": "pass", "reason": "r"},
                           {"kind": "inclusion", "text": "y", "effect": "unknown", "needs": "n"},
                           {"kind": "exclusion", "text": "z", "effect": "blocks", "reason": "q"}],
            "open_questions": ["还缺一份病理"]}
    out = visual.visual(card)
    assert out["counts"] == {"pass": 1, "unknown": 1, "blocks": 1} and out["checked"]
    assert out["lead_city"] == "合肥" and out["site_count"] == 2
    assert out["chips"] == ["随机对照", "开放", "多中心"] and out["missing"] == ["还缺一份病理"]
    bare = visual.visual({"eligibility": {"inclusion": ["x"], "exclusion": []}})
    assert bare["counts"] == {"pass": 0, "unknown": 1, "blocks": 0} and not bare["checked"] and bare["missing"] == []
