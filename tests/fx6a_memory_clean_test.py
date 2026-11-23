"""FX6A-3: remembered lines are short facts about him; markers, meta comments, symptoms and one-off requests stay out."""
import pytest

from superline.integrations import memory as M
from superline.tools import memory_items


@pytest.mark.parametrize("raw,expected", [
    ("# 早上练盆底肌", ["早上练盆底肌"]),
    ("**喜欢早上散步**", ["喜欢早上散步"]),
    ("用户自述：他喜欢早上散步", ["喜欢早上散步"]),
    ("你说的：不爱吃甜食", ["不爱吃甜食"]),
    ("用户说他想约周四上午复诊", ["想约周四上午复诊"]),
    ("# 复诊偏好\n\n- 以后复查都约周一下午。", ["以后复查都约周一下午"]),
])
def test_markers_and_speaker_prefixes_are_removed(raw, expected):
    assert M.memory_sentences(raw) == expected


@pytest.mark.parametrize("meta", [
    "未说明拔除何种管路、时间及既往病史", "这条记忆是关于复查的", "无法确定具体时间", "需进一步确认用药情况",
])
def test_meta_commentary_is_dropped(meta):
    assert M.memory_sentences(meta) == []


@pytest.mark.parametrize("said,symptom", [
    ("拔管后一直尿不出来", True), ("夜里发热，睡不好", True), ("今天头晕恶心", True), ("小便有点疼", True),
    ("我喜欢早上散步", False), ("以后复查都约周一下午", False), ("复诊陪同人是我哥哥", False),
    ("怕疼，抽血想躺着", False),
])
def test_acute_symptoms_are_recognised(said, symptom):
    assert M.looks_like_symptom(said) is symptom


def test_symptom_turns_are_not_sent_to_memory_unless_he_asks_to_remember():
    turn = [{"role": "user", "text": "拔管后一直尿不出来"}, {"role": "user", "text": "我喜欢早上散步"},
            {"role": "user", "text": "夜里发热，记住这件事"}]
    kept = [m["text"] for m in M.patient_messages(turn)]
    assert kept == ["我喜欢早上散步", "夜里发热，记住这件事"]


def test_old_stored_lines_are_cleaned_when_shown(fx6a_project):
    texts = fx6a_project([
        "# 拔管后排尿困难\n\n- 用户自述：拔管后一直尿不出来（2026-11-23）",
        "未说明拔除何种管路、时间及既往病史",
        "# 以后复查都约周一下午",
    ])
    assert texts == ["以后复查都约周一下午"]


@pytest.fixture
def fx6a_project():
    def run(texts):
        lines = [{"line_id": f"mem:nm_{i}", "text": t, "category": "about", "created_at": "2026-11-23T10:00:00+08:00",
                  "source": {"date": "2026-11-23", "text": None}} for i, t in enumerate(texts)]
        snapshot = {"groups": {"about": lines, "habit": [], "doing": []}, "forgotten": []}
        return [x["text"] for x in memory_items.project("PT-fx6a-clean", snapshot)]
    return run
