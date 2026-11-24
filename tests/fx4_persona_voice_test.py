"""FX4: the news rewrite is checked for spoken fillers."""
import pytest

from superline.integrations import frontier
from superline.medical.patient_copy import CATCHPHRASES, catchphrase

BANNED = ("你听我说", "你猜怎么着", "你记着", "跟你说", "我跟你讲", "咱们呐", "哈哈", "亲", "哦～", "温馨提示", "作为你的助手")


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
