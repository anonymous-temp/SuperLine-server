"""FX6A-3: strip formatting from stored lines and keep the platform-provided wording."""
import pytest

from superline.integrations import memory as M
from superline.tools import memory_items


@pytest.mark.parametrize("raw,expected", [
    ("# 早上练盆底肌", ["早上练盆底肌"]),
    ("**喜欢早上散步**", ["喜欢早上散步"]),
    ("用户说他想约周四上午复诊", ["用户说他想约周四上午复诊"]),
    ("# 复诊偏好\n\n- 以后复查都约周一下午。", ["以后复查都约周一下午"]),
])
def test_memory_formatting_is_removed(raw, expected):
    assert M.memory_sentences(raw) == expected


@pytest.mark.parametrize("meta", [
    "未说明拔除何种管路、时间及既往病史", "这条记忆是关于复查的", "无法确定具体时间", "需进一步确认用药情况",
])
def test_platform_wording_is_retained(meta):
    assert M.memory_sentences(meta) == [meta]


def test_old_stored_lines_keep_content_when_shown(fx6a_project):
    texts = fx6a_project([
        "# 拔管后排尿困难\n\n- 用户自述：拔管后一直尿不出来（2026-11-23）",
        "未说明拔除何种管路、时间及既往病史",
        "# 以后复查都约周一下午",
    ])
    assert set(texts) == {"用户你说的：拔管后一直尿不出来", "未说明拔除何种管路、时间及既往病史", "以后复查都约周一下午"}


@pytest.fixture
def fx6a_project():
    def run(texts):
        lines = [{"line_id": f"mem:nm_{i}", "text": t, "category": "about", "created_at": "2026-11-23T10:00:00+08:00",
                  "source": {"date": "2026-11-23", "text": None}} for i, t in enumerate(texts)]
        snapshot = {"groups": {"about": lines, "habit": [], "doing": []}, "forgotten": []}
        return [x["text"] for x in memory_items.project("PT-fx6a-clean", snapshot)]
    return run
