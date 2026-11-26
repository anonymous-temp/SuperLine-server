"""FX4 (R18): the news rewrite is checked for format only — three Chinese sentences of bounded length, no link, no
statistical notation. Wording (fillers, advice, exclamation) is the rewrite prompt's job, not a word list."""
import pytest

from superline.integrations import frontier

GOOD = "研究纳入了 80 名做过手术的男性。他们随访了两年。结果还不能下定论。"


def test_clean_rewrite_passes():
    assert frontier.validate_rewrite(GOOD)[0]


@pytest.mark.parametrize("bad", [
    "研究纳入了 80 名男性。他们随访了两年。",                                   # two sentences
    "Study of 80 men。他们随访了两年。结果还不能下定论。",                       # not Chinese
    "研究纳入了 80 名男性。详见 https://example.org/a。结果还不能下定论。",      # a link
    "研究纳入了 80 名男性。风险下降 HR=0.7。结果还不能下定论。"])                # statistical notation
def test_format_problems_are_rejected(bad):
    sents, why = frontier.validate_rewrite(bad)
    assert sents is None and why


def test_wording_is_not_judged_by_a_word_list():
    assert frontier.validate_rewrite("你听我说，这项研究有新发现。他们随访了两年。结果还不能下定论。")[0]
