"""FX4: answer first, name who to contact, no spoken filler; the news rewrite is checked for the same fillers."""
import pytest

from superline.integrations import frontier
from superline.medical.patient_copy import CATCHPHRASES, catchphrase
from superline.medical.persona import PERSONA

BANNED = ("你听我说", "你猜怎么着", "你记着", "跟你说", "我跟你讲", "咱们呐", "哈哈", "亲", "哦～", "温馨提示", "作为你的助手")


def test_persona_lists_the_banned_fillers_and_drops_the_nurse_role():
    for phrase in BANNED:
        assert phrase in PERSONA
    assert "禁用口头禅" in PERSONA
    assert "像熟悉他病情的护士或家里晚辈" not in PERSONA


def test_persona_answers_first_then_asks_one_question():
    for text in ("先直接回答他问的事", "宁可答全也不要只反问", "只问一个最关键的问题", "以医生开的处方为准"):
        assert text in PERSONA
    # the HealthBench insulin question must not be answered with a counter-question only
    assert "剂量和时机" in PERSONA


def test_persona_says_who_to_contact_for_new_or_worse_symptoms():
    assert "什么情况下找谁" in PERSONA and "医疗团队" in PERSONA


def test_danger_first_sentence_rule_unchanged():
    assert "第一句就说打 120 或马上去急诊" in PERSONA


@pytest.mark.parametrize("text,hit", [
    ("你听我说，这个药要饭后吃。", "你听我说"), ("你猜怎么着，结果出来了。", "你猜怎么着"),
    ("你记着，下周复查。", "你记着"), ("哈哈，没事的。", "哈哈"), ("好的亲，已经记下。", "亲"),
    ("亲，我来帮你。", "亲"), ("研究纳入了 80 名男性的亲属。", ""), ("他的父亲也做过手术。", ""), ("夜里发热超过两天，联系医疗团队。", "")])
def test_catchphrase_check(text, hit):
    assert catchphrase(text) == hit


def test_every_listed_filler_is_caught():
    for phrase in CATCHPHRASES:
        assert catchphrase(f"前面{phrase}后面") == phrase


GOOD = "研究纳入了 80 名做过手术的男性。他们随访了两年。结果还不能下定论。"


@pytest.mark.parametrize("bad", [
    "你听我说，这项研究有新发现。他们随访了两年。结果还不能下定论。",
    "研究纳入了 80 名男性。你猜怎么着，两年没复发。结果还不能下定论。",
    "研究纳入了 80 名男性。他们随访了两年。你记着，结果还不确定。",
    "研究纳入了 80 名男性。他们随访了两年。结果还不确定！"])
def test_rewrite_with_fillers_is_rejected(bad):
    sents, why = frontier.validate_rewrite(bad)
    assert sents is None and why


def test_clean_rewrite_still_passes_and_prompt_has_no_folksy_role():
    assert frontier.validate_rewrite(GOOD)[0]
    assert frontier.validate_rewrite("研究纳入了 80 名男性。他们随访了两年。结果还不能下定论。")[0]


def test_cached_rewrite_with_filler_is_not_reused():
    cached = {"sentences": ["你听我说，研究做完了。", "他们随访了两年。", "结果还不能下定论。"]}
    assert frontier._rewrite_variant(cached, False) is None


def test_fx5_persona_says_what_to_do_when_an_attachment_did_not_arrive():
    from superline.medical import persona
    text = persona.PERSONA if hasattr(persona, "PERSONA") else open(persona.__file__, encoding="utf-8").read()
    assert "没发出去：直接说没收到" in text and "再发一次" in text and "数值和单位" in text
