"""News decoding preserves evidence and validates the card format."""
import pytest

from superline.integrations import frontier

GOOD = "研究纳入了 80 名做过手术的男性。他们随访了两年。结果还不能下定论。"


def test_clean_rewrite_passes():
    assert frontier.validate_rewrite(GOOD)[0]


@pytest.mark.parametrize("bad", ["A study of 80 men.", "见 https://example.org/a。"])
def test_format_problems_are_rejected(bad):
    sents, why = frontier.validate_rewrite(bad)
    assert sents is None and why


def test_result_keeps_effect_sizes_and_supports_variable_length():
    text = "研究纳入了 80 名男性。风险下降（HR=0.7）。"
    assert frontier.validate_rewrite(text) == (["研究纳入了 80 名男性。", "风险下降（HR=0.7）。"], "")


def test_wording_is_not_judged_by_a_word_list():
    assert frontier.validate_rewrite("你听我说，这项研究有新发现。他们随访了两年。结果还不能下定论。")[0]
