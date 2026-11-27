"""FX3 item 6: a news rewrite tells the study as it is and never places the reader in the study population."""
import asyncio
import json

import httpx
import pytest

from superline.config import CONFIG
from superline.integrations import frontier

ITEM = {"item_id": "fx3:pads", "title": "术后盆底训练与尿垫用量的观察研究",
        "summary": "研究随访 80 名根治术后男性，规律盆底训练组报告的尿垫用量更少；研究未随机分组。",
        "source": "示例期刊", "url": "https://example.invalid/study/pads"}

# r11 news-pads-1 and BioLaySumm eLife-4, as written (with 您) and with 你, plus same-kind rewordings.
READER_IN_STUDY = [
    "这项研究随访了80名像您这样的术后患者。规律训练组报告用的尿垫少一些。研究没随机分组，证据还不确定。",
    "这项研究随访了80名像你这样的术后患者。规律训练组报告用的尿垫少一些。研究没随机分组，证据还不确定。",
    "研究让你这类先天失音乐者听辨句子。失音乐组两处脑区连接明显降低。这是十五人对十五人的研究。",
    "和你一样做过手术的80人参加了研究。规律训练的人尿垫用得少一些。研究没随机分组，证据还不确定。",
    "研究找了一批跟您差不多的男性。规律训练的人尿垫用得少一些。研究没随机分组，证据还不确定。",
    "研究里有很多你这种做过手术的人。规律训练的人尿垫用得少一些。研究没随机分组，证据还不确定。",
]
ABOUT_THE_STUDY = "研究随访了80名做过手术的男性。规律训练组用的尿垫少一些。研究没随机分组，证据还不确定。"
SIMILAR = "研究的是一种同类的药。这说的是同类的药，不是你在用的那种。证据还需要更多研究确认。"


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch, wall_clock):
    monkeypatch.setattr(CONFIG, "home", tmp_path)
    wall_clock.set("2026-11-18T10:00:00+08:00")
    from superline.ledger.seed import seed
    seed()
    yield
    frontier.set_llm_transport(None)


def scripted(replies, seen):
    state = {"i": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content)["messages"]
        seen.append(messages)
        out = replies[min(state["i"], len(replies) - 1)]
        state["i"] += 1
        return httpx.Response(200, json={"choices": [{"message": {"content": out}}]})
    return httpx.MockTransport(handler)


def sentences(text):
    return [part + "。" for part in text.split("。") if part]


ACCEPT = json.dumps({"accepted": True})
REJECT = json.dumps({"accepted": False, "reason": "The reader is treated as a study participant."})


@pytest.mark.parametrize("text", READER_IN_STUDY)
def test_rewrite_that_puts_the_reader_in_the_study_is_rejected(text):
    frontier.upsert_items([ITEM])
    seen = []
    frontier.set_llm_transport(scripted([text, REJECT, text, REJECT], seen))
    assert asyncio.run(frontier.rewrite(ITEM)) is None
    review = json.loads(seen[1][1]["content"])
    assert review["source_text"] == ITEM["summary"] and review["candidate"] == sentences(text)
    assert "study participant" in seen[1][0]["content"]
    assert not frontier._json_col(ITEM["item_id"], "rewrite_json")


@pytest.mark.parametrize(("text", "similar"), [(ABOUT_THE_STUDY, False), (SIMILAR, True)])
def test_review_receives_the_study_text_and_drug_relation(text, similar):
    frontier.upsert_items([ITEM])
    seen = []
    frontier.set_llm_transport(scripted([text, ACCEPT], seen))
    assert asyncio.run(frontier.rewrite(ITEM, similar))["sentences"] == sentences(text)
    assert json.loads(seen[1][1]["content"])["related_drug_only"] is similar


def test_rewrite_retries_a_rejected_reader_summary_and_keeps_only_the_reviewed_one():
    frontier.upsert_items([ITEM])
    seen = []
    frontier.set_llm_transport(scripted([READER_IN_STUDY[1], REJECT, ABOUT_THE_STUDY, ACCEPT], seen))
    assert asyncio.run(frontier.rewrite(ITEM))["sentences"] == sentences(ABOUT_THE_STUDY)
    assert len(seen) == 4


def test_a_cached_rewrite_without_a_source_review_is_not_served_again():
    frontier.upsert_items([ITEM])
    frontier._save_col(ITEM["item_id"], "rewrite_json", {"sentences": sentences(READER_IN_STUDY[0])})
    seen = []
    frontier.set_llm_transport(scripted([ABOUT_THE_STUDY, ACCEPT], seen))
    row = asyncio.run(frontier.rewrite(ITEM))
    assert len(seen) == 2 and row["sentences"] == sentences(ABOUT_THE_STUDY)
    assert asyncio.run(frontier.rewrite(ITEM)) == row and len(seen) == 2


def test_effect_size_follow_up_and_uncertainty_survive_cache_and_card():
    text = "研究观察了80人，为期12个月。主要结局从18%降至12%，相差6个百分点。HR 0.75（95% CI 0.48–1.17）。区间较宽，真实差异仍不确定。"
    item = {**ITEM, "summary": text}
    frontier.upsert_items([item])
    frontier.set_llm_transport(scripted([text, ACCEPT], []))
    row = asyncio.run(frontier.rewrite(item))
    assert frontier._card_item(item, row)["sentences"] == sentences(text)
    assert asyncio.run(frontier.rewrite(item)) == row
