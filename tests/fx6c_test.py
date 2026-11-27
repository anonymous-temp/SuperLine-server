"""FX6C (r12rc2 phone walk): news summaries preserve study results and limitations; a check-in says what it recorded."""
import pytest

from superline.integrations import frontier
from tests.s1_support import call, client, s1_home  # noqa: F401

# DV U11: the third news item's summary showed "p=0.212、B=0.075". The same class, as summaries write it.
STATISTICS = [
    "两组的尿控恢复没有明显差别（p=0.212）。",
    "回归分析显示训练时长与尿垫减少有关，B=0.075，p=0.212。",
    "训练组漏尿量更少，P<0.05。",
    "盆底训练组恢复更快，差异有统计学意义。",
    "术后 3 个月控尿率为 82.1%±6.3%。",
    "与对照组相比 β=-0.41，95%CI 为 -0.62 至 -0.20。",
    "组间比较 χ²=4.21，p 值为 0.04。",
    "风险降低（OR 0.62）。",
    "相关系数 r=0.31，两者相关。",
    "共纳入 120 名患者（n=120），t=2.31。",
]
PLAIN = ["研究随访了 120 名做过根治手术的男性。", "规律做盆底训练的人，三个月后用的尿垫少一些。", "研究没有随机分组，结论还要更多研究确认。"]


@pytest.mark.parametrize("sentence", STATISTICS)
def test_news_summaries_keep_the_source_statistics(sentence):
    shown = frontier.patient_news_sentences("".join([*PLAIN, sentence]))
    assert shown == [*PLAIN, sentence]


def test_older_rewrites_need_review_regardless_of_statistics():
    item = {"title": "Follow-up", "summary": "训练组漏尿更少，p=0.03。"}
    sentences, why = frontier.validate_rewrite(item["summary"])
    assert sentences == [item["summary"]] and not why
    assert frontier._rewrite_variant({"sentences": sentences}, False, item) is None


def test_a_symptom_checkin_says_what_was_recorded(client):  # noqa: F811
    # DV R1c: "打卡：今天发高烧39度，还寒战" was stored as x_symptom and the reply said nothing about it.
    only = call(client, "checkin", {"symptoms": "发高烧39度，寒战", "request_id": "fx6c-symptom"})
    assert only["ok"]
    assert "发高烧39度，寒战" in only["say"] and "症状" in only["say"] and "还有你说的症状" not in only["say"]
    assert only["data"]["observed_at"] == "2026-11-18" and "11 月 18 日" in only["say"]


def test_a_checkin_with_counts_and_a_symptom_says_both(client):  # noqa: F811
    both = call(client, "checkin", {"pads": 2, "symptoms": "小便时有点疼", "request_id": "fx6c-both"})
    assert "用了 2 片垫" in both["say"] and "小便时有点疼" in both["say"] and "还有你说的症状" not in both["say"]
    assert both["data"]["observed_at"] == "2026-11-18" and "11 月 18 日" in both["say"]
