import json
import re
from pathlib import Path

import pytest

from superline.medical import bootstrap_fields
from superline.medical.persona import PERSONA
from tests.test_contracts import validator

ROOT = Path(__file__).resolve().parents[1]
BASE = "https://phone.test"


@pytest.mark.parametrize("switch,enabled", [(None, True), ("1", True), ("true", True),
                                          ("0", False), ("OFF", False), ("false", False)])
def test_layer_switch_and_public_urls(monkeypatch, switch, enabled):
    monkeypatch.delenv("SUPERLINE_MEDICAL_LAYER", raising=False)
    monkeypatch.delenv("SUPERLINE_VOICE_BASE", raising=False)
    if switch is not None:
        monkeypatch.setenv("SUPERLINE_MEDICAL_LAYER", switch)
    fields = bootstrap_fields(BASE)
    layer = fields["medical_layer"]
    assert layer["enabled"] is enabled
    assert layer["snapshot_url"] == BASE + "/app/v1/snapshot"
    assert fields["documents"]["upload_url"] == BASE + "/app/v1/uploads"
    assert fields["voice"]["realtime_url"] == "wss://phone.test/inputbase/voice-input/realtime"
    monkeypatch.setenv("SUPERLINE_VOICE_BASE", "https://voice.test/service/")
    assert bootstrap_fields(BASE)["voice"] == {
        "realtime_url": "wss://voice.test/service/inputbase/voice-input/realtime",
        "health_url": "https://voice.test/service/inputbase/voice-input/health",
        "language": "zh-CN", "finish_timeout_s": 30,
    }


@pytest.mark.parametrize("value,expected", [("60", 60), ("0", 30), ("bad", 30), ("1000", 30)])
def test_managed_transcription_timeout(monkeypatch, value, expected):
    monkeypatch.setenv("SUPERLINE_VOICE_FINISH_TIMEOUT_S", value)
    assert bootstrap_fields(BASE)["voice"]["finish_timeout_s"] == expected


def test_tool_groups_cover_catalogue_once():
    groups = bootstrap_fields(BASE)["medical_layer"]["tool_groups"]
    tools = json.loads((ROOT / "contracts/tools.json").read_text())["tools"]
    names = [name for items in groups.values() for name in items]
    assert set(names) == {t["name"] for t in tools if "feature" not in t} | {"patient_snapshot", "health_overview"}
    assert len(names) == len(set(names))
    assert set(groups["overview"]) >= {"patient_snapshot", "health_overview"}
    assert "appointment_record" in groups["booking"] and "ledger_query" in groups["records"]
    assert "kb_label" in groups["knowledge"]


def test_persona_is_short_principles_with_phone_before_health():
    """Roles and principles only: no tool ids, no card markers, no lists of forbidden words."""
    assert len(PERSONA) <= 700 and len([p for p in PERSONA.split("\n") if p.strip()]) <= 5
    assert PERSONA.startswith("你是 SuperLine") and PERSONA.index("手机") < PERSONA.index("健康记录")
    for term in ("上网", "文件", "提醒", "确认卡", "推演", "120", "日期表", "按工具返回的结果如实说"):
        assert term in PERSONA
    assert not re.search(r"superline-card|card_[a-z0-9]|卡片标记|每句.{0,8}(周叔|称呼)|禁用|不许|例句", PERSONA)


def test_generic_skills_match_their_sources():
    skills = bootstrap_fields(BASE)["medical_layer"]["skills"]
    assert len({s["name"] for s in skills}) == len(skills) == 4
    assert "continence-followup" not in {s["name"] for s in skills}
    for skill in skills:
        raw = (ROOT / "superline/medical/skills" / skill["name"] / "SKILL.md").read_text()
        assert raw.startswith(f"---\nname: {skill['name']}\ndescription: {skill['description']}\n---\n")
        assert raw.split("\n---\n", 1)[1].strip() == skill["content"]
        assert all(section in skill["content"] for section in ("使用时机", "工具", "输出", "边界"))


def test_v2_schema_rejects_incomplete_blocks():
    sample, = json.loads((ROOT / "contracts/fixtures/bootstrap.v2.json").read_text())
    v = validator("bootstrap.v2")
    for block, field in [("medical_layer", "enabled"), ("voice", "finish_timeout_s"), ("documents", "accept")]:
        modified = {**sample, block: {k: val for k, val in sample[block].items() if k != field}}
        assert not v.is_valid(modified)


def test_actions_pages_and_push_match_round_three():
    layer = bootstrap_fields(BASE)["medical_layer"]
    assert [(a["id"], a["action"], a.get("text")) for a in layer["quick_actions"]] == [
        ("lab_photo", "camera", None), ("booking", "fill", "帮我约"),
        ("news", "send", "最近有什么和我有关的新进展？"), ("trials", "send", "有没有适合我的临床试验？")]
    assert [(p["id"], p["title"]) for p in layer["pages"]] == [
        ("trajectory", "我的轨迹"), ("memory", "我的记忆"), ("foryou", "与你相关")]
    assert layer["push"] == {"news_daily_max": 1, "quiet_hours": ["22:00", "07:30"]}
