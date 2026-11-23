import asyncio
import json
from datetime import timedelta

import httpx
import pytest

from superline import bus, clock
from superline.config import CONFIG
from superline.integrations import frontier
from superline.integrations.base import Unavailable
from superline.tools import news
from tests.c2_frontier_test_support import GOOD, deepseek_transport

P = "P000043"


class Ctx:
    patient = P
    request_id = None
    reason = None


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch, wall_clock):
    monkeypatch.setattr(CONFIG, "home", tmp_path)
    wall_clock.set("2026-11-18T10:00:00+08:00")
    from superline.ledger.seed import seed
    seed()
    frontier._interest_cache.clear()
    frontier._busy.clear()
    frontier.set_adapter(frontier.FakeAdapter())
    cards, posts = [], []

    def make_card(patient, title, data):
        cards.append(data)
        return f"card_{len(cards):012x}"

    def post(patient, speak, hint, card, conn):
        posts.append({"speak": speak, "hint": hint, "card": card})
        return len(posts)
    monkeypatch.setattr(frontier, "_make_card", make_card)
    monkeypatch.setattr(frontier, "_post_message", post)
    frontier.set_llm_transport(deepseek_transport())
    yield {"cards": cards, "posts": posts}
    frontier.set_adapter(None)
    frontier.set_llm_transport(None)


def run(coro):
    return asyncio.run(coro)


def seed_items():
    items = run(frontier.FakeAdapter().recent(None, 100))
    frontier.upsert_items(items)
    return items


def test_fake_has_fifteen_fixtures_under_example_org():
    items = run(frontier.FakeAdapter().recent(None, 100))
    assert len(items) == 15
    assert all("example.org" in i["url"] for i in items)


def test_score_ranks_his_items_first_and_drops_irrelevant():
    items = seed_items()
    prof = frontier.profile_for(P)
    assert "rezvilutamide" in prof["drugs"] and "triptorelin" in prof["drugs"] and prof["continence"]
    sc = {i["item_id"]: frontier.score_item(i, prof, []) for i in items}
    top = sorted(sc, key=lambda k: sc[k]["score"], reverse=True)[:4]
    assert set(top) == {"fr:a01", "fr:a02", "fr:a03", "fr:a04"} or {"fr:a01", "fr:a02", "fr:a03"} <= set(top)
    assert all(not sc[k]["relevant"] for k in sc if k.startswith("fr:b"))
    assert not sc["fr:a08"]["relevant"]  # advanced mCRPC is not his stage
    assert sc["fr:a01"]["reasons"]


def test_interest_from_memory_raises_score(monkeypatch):
    class Mem:
        async def recall(self, subject, query, limit=8):
            return [{"text": "他关心饮食和营养"}]
    import superline.integrations as integ
    monkeypatch.setattr(integ, "get_memory", lambda: Mem())
    assert run(frontier.interests_of(P)) == ["饮食"]
    frontier._interest_cache.clear()

    class Down:
        async def recall(self, *a, **k):
            raise Unavailable("down")
    monkeypatch.setattr(integ, "get_memory", lambda: Down())
    assert run(frontier.interests_of(P)) == []


@pytest.mark.parametrize("text,ok", [
    (GOOD, True),
    ("只有一句话。", False),
    ("一。二。三。四。", False),
    ("研究纳入了前列腺癌患者。结果有改善。建议您服用这种药。", False),
    ("研究纳入了前列腺癌患者。结果有改善，应该停药观察。证据较少。", False),
    ("研究纳入了前列腺癌患者。结果来自\u660e\u65e5\u5c9b医院。证据较少。", False),
    ("研究纳入了前列腺癌患者。详见 https://example.org/x。证据较少。", False),
    ('{"sentences": ["研究纳入了前列腺癌患者。", "结果显示有改善。", "证据还比较少。"]}', True),
])
def test_validate_rewrite(text, ok):
    sents, _ = frontier.validate_rewrite(text)
    assert (sents is not None) == ok
    if ok:
        assert len(sents) == 3


def test_rewrite_retries_once_then_skips_and_caches():
    item = seed_items()[0]
    frontier.set_llm_transport(deepseek_transport(["建议您马上停药。"]))
    assert run(frontier.rewrite(item)) is None
    assert frontier.llm_call_count() >= 2
    calls = []
    frontier.set_llm_transport(deepseek_transport(["建议您马上停药。", GOOD], calls=calls))
    rw = run(frontier.rewrite(item))
    assert rw and len(rw["sentences"]) == 3 and calls == ["rewrite", "rewrite"]
    calls.clear()
    assert run(frontier.rewrite(item)) == rw and calls == []  # cached per item


def test_llm_check_cached_per_item_and_profile():
    items = seed_items()
    calls = []
    frontier.set_llm_transport(deepseek_transport(calls=calls))
    prof = frontier.profile_for(P)
    run(frontier.llm_check(items[0], prof, []))
    run(frontier.llm_check(items[0], prof, []))
    assert calls == ["check"]
    run(frontier.llm_check(items[0], prof, ["盆底"]))  # profile changed -> new check
    assert calls == ["check", "check"]


def test_push_cycle_only_his_topics_with_sources_and_event(env, wall_clock):
    seed_items()
    wall_clock.set("2026-11-18T09:00:00+08:00")
    got = run(frontier.push_cycle(P))
    assert len(got) == 1
    wall_clock.set("2026-11-18T13:00:00+08:00")
    got += run(frontier.push_cycle(P))
    assert len(got) == 1
    wall_clock.set("2026-11-18T18:00:00+08:00")
    assert run(frontier.push_cycle(P)) == []  # cap of one per day
    for push in got:
        it = frontier.get_item(push["item_id"])
        assert it["item_id"] in {"fr:a01", "fr:a02", "fr:a03", "fr:a04", "fr:a05", "fr:a06"}
        assert it["url"].startswith("https://example.org")
    for c in env["cards"]:
        assert len(c["sentences"]) == 3 and c["source"]["url"] and c["disclaimer"] == "这不是治疗建议"
    assert len(env["posts"]) == 1 and all(p["card"] for p in env["posts"])
    assert [e for e in bus.recent(50) if e["kind"] == "xiaoyin.news_push"][-1]["target"]["id"] == P
    assert sum(item["pushed"] for item in frontier.foryou_view(P)) == 1


def test_not_while_busy_and_not_in_quiet_hours(env, wall_clock):
    seed_items()
    wall_clock.set("2026-11-18T09:00:00+08:00")
    frontier.set_busy(P, True)
    assert run(frontier.push_cycle(P)) == []
    frontier.set_busy(P, False)
    for hhmm in ("22:00:00", "23:30:00", "03:00:00", "07:29:00"):
        wall_clock.set(f"2026-11-19T{hhmm}+08:00")
        assert run(frontier.push_cycle(P)) == [], hhmm
    wall_clock.set("2026-11-19T07:31:00+08:00")
    assert len(run(frontier.push_cycle(P))) == 1


def test_daily_limit_blocks_second_push(wall_clock):
    seed_items()
    wall_clock.set("2026-11-18T09:00:00+08:00")
    assert len(run(frontier.push_cycle(P))) == 1
    wall_clock.set("2026-11-18T10:00:00+08:00")
    assert run(frontier.push_cycle(P)) == []


def test_llm_no_vetoes_push(wall_clock):
    seed_items()
    frontier.set_llm_transport(deepseek_transport(yes=lambda t: False))
    wall_clock.set("2026-11-18T09:00:00+08:00")
    assert run(frontier.push_cycle(P)) == []


def test_model_down_defers_without_inventing(env, wall_clock):
    seed_items()

    def boom(request):
        return httpx.Response(500, text="secret-echo")
    frontier.set_llm_transport(httpx.MockTransport(boom))
    wall_clock.set("2026-11-18T09:00:00+08:00")
    assert run(frontier.push_cycle(P)) == [] and env["posts"] == []


def test_less_feedback_reduces_next_days_cap(env, wall_clock):
    seed_items()
    wall_clock.set("2026-11-18T09:00:00+08:00")
    assert frontier.daily_cap(P) == 1
    first = run(frontier.push_cycle(P))[0]
    run(news.news_feedback(Ctx(), {"feedback": "less", "item_id": first["item_id"], "request_id": "fb-test-0001"}))
    assert frontier.daily_cap(P) == 0
    wall_clock.set("2026-11-19T09:00:00+08:00")
    n1 = run(frontier.push_cycle(P))
    wall_clock.set("2026-11-19T14:00:00+08:00")
    n2 = run(frontier.push_cycle(P))
    assert n1 == n2 == []
    wall_clock.set("2026-12-04T09:00:00+08:00")  # 14 days later it recovers
    assert frontier.daily_cap(P) == 1


def test_not_this_kind_blocks_topic(wall_clock):
    seed_items()
    wall_clock.set("2026-11-18T09:00:00+08:00")
    first = run(frontier.push_cycle(P))[0]
    topic = frontier.record_feedback(P, "not_this_kind", first["item_id"])["topic"]
    assert topic
    wall_clock.set("2026-11-19T09:00:00+08:00")
    for _ in range(3):
        for push in run(frontier.push_cycle(P)):
            assert frontier.topic_of(frontier.get_item(push["item_id"])) != topic
        wall_clock.set(clock.real.iso(clock.real.now() + timedelta(hours=4)))


def test_handlers(env, wall_clock):
    seed_items()
    wall_clock.set("2026-11-18T09:00:00+08:00")
    r = run(news.news_for_me(Ctx(), {}))
    assert r["data"]["items"] == [] and "今天没有" in r["say"]
    run(frontier.push_cycle(P))
    r = run(news.news_for_me(Ctx(), {}))
    assert len(r["data"]["items"]) == 1 and r["card"] and len(r["data"]["items"][0]["sentences"]) == 3
    s = run(news.news_search(Ctx(), {"query": "盆底", "limit": 2}))
    assert s["data"]["items"] and all(i["source"]["url"] for i in s["data"]["items"])
    assert all(len(i["sentences"]) == 3 for i in s["data"]["items"])
    assert "不是治疗建议" in s["say"]
    with pytest.raises(news.ToolError) as e:
        run(news.news_feedback(Ctx(), {"feedback": "bad", "request_id": "fb-test-0002"}))
    assert e.value.code == "invalid_argument"
    with pytest.raises(news.ToolError) as e:
        run(news.news_feedback(Ctx(), {"feedback": "useful", "item_id": "fr:nope", "request_id": "fb-test-0003"}))
    assert e.value.code == "not_found"
    ok = run(news.news_feedback(Ctx(), {"feedback": "useful", "request_id": "fb-test-0004"}))
    assert ok["data"]["status"] == "recorded"


def test_search_unavailable_is_an_error(monkeypatch):
    class Down:
        async def search(self, q, n):
            raise Unavailable("down")
    frontier.set_adapter(Down())
    with pytest.raises(news.ToolError) as e:
        run(news.news_search(Ctx(), {"query": "x"}))
    assert e.value.code == "unavailable"


def test_poll_publishes_events_and_pushes(env, wall_clock):
    from superline import population
    wall_clock.set("2026-11-18T09:00:00+08:00")
    before = len(bus.recent(500))
    new = run(frontier.poll_once(force=True))
    assert len(new) == 15
    ev = [e for e in bus.recent(500)[before:] if e["kind"] == "frontier.publish"]
    assert ev and all(e["data"]["relevant"] > 0 for e in ev)
    by_id = {e["data"]["item_id"]: e["data"] for e in ev}
    assert "fr:b01" not in by_id  # irrelevant to the population too
    assert sum(e["data"]["pushed"] for e in ev) == 1
    assert by_id["fr:a01"]["relevant"] <= CONFIG.pop_n
    assert run(frontier.poll_once()) == []  # pacing gate
    assert run(frontier.poll_once(force=True)) == []  # nothing new
    run(population._shutdown())


# --------------------------------------------------------------------------- platform adapter

def _platform(handler):
    acct = {"base": "https://platform.example.org", "username": "svc", "password": "pw"}
    return frontier.PlatformAdapter(transport=httpx.MockTransport(handler), account=acct)


def _card(i, url=None, title="前列腺癌术后新进展"):
    return {"id": f"id{i:012d}", "title": title, "titleZh": title, "summary": "导读", "url": url or f"https://example.org/p/{i}",
            "source": {"name": "示例期刊"}, "publishedAt": "2026-11-17T00:00:00.000Z", "lang": "en",
            "tags": [{"slug": "prostatic-neoplasms", "name": "前列腺癌"}], "specialties": [{"key": "urology", "label": "泌尿外科"}]}


def test_platform_login_once_headers_dedupe_and_relogin():
    log = []
    state = {"expire": False}

    def handler(request: httpx.Request):
        log.append((request.method, request.url.path, dict(request.url.params)))
        assert "origin" not in {k.lower() for k in request.headers}
        assert request.headers["X-Request-Id"]
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"data": {"csrfToken": "x"}}, headers={"set-cookie": "os_session=abc; Path=/"})
        if state["expire"] and request.headers.get("cookie", "").endswith("abc") and not state.get("fresh"):
            state["fresh"] = True
            return httpx.Response(401, json={"error": "x", "code": "unauthorized"})
        assert "os_session=abc" in request.headers.get("cookie", "")
        p = request.url.params
        if p.get("tag") == "prostatic-neoplasms":
            return httpx.Response(200, json={"data": {"items": [_card(1), _card(2)]}})
        if p.get("tag") == "urinary-incontinence":
            return httpx.Response(200, json={"data": {"items": [_card(2), _card(3, url="https://example.org/p/1")]}})
        return httpx.Response(200, json={"data": {"items": [_card(4)]}})

    a = _platform(handler)
    items = run(a.recent(None, 100))
    logins = [l for l in log if l[1] == "/api/auth/login"]
    assert len(logins) == 1
    gets = [l[2] for l in log if l[1] == "/api/frontier/items"]
    assert len(gets) == 6 and all(g["view"] == "all" and g["window"] == "30d" and g["by"] == "published" for g in gets)
    assert {g.get("tag") for g in gets} >= {"prostatic-neoplasms", "urinary-incontinence"}
    assert any(g.get("specialty") == "urology" for g in gets)
    assert {g.get("q") for g in gets if g.get("q")} == {"盆底", "雄激素剥夺", "前列腺癌术后"}
    assert [i["item_id"] for i in items] == ["fr:id" + "%012d" % n for n in (1, 2, 4)]  # duplicate id and duplicate url dropped
    assert items[0]["source"] == "示例期刊" and "前列腺癌" in items[0]["topics"] and items[0]["published_at"].endswith("+08:00")
    run(a.recent(None, 100))
    assert len([l for l in log if l[1] == "/api/auth/login"]) == 1  # session reused
    state["expire"] = True
    run(a.search("盆底", 5))
    assert len([l for l in log if l[1] == "/api/auth/login"]) == 2  # re-login after 401


def test_platform_errors_are_unavailable():
    def handler(request):
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"data": {}})
        return httpx.Response(404, json={"error": "off", "code": "frontier_not_enabled"})
    with pytest.raises(Unavailable):
        run(_platform(handler).recent(None, 10))

    def down(request):
        raise httpx.ConnectError("nope")
    with pytest.raises(Unavailable):
        run(_platform(down).search("x", 3))


def test_platform_detail_returns_abstract():
    def handler(request):
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"data": {}})
        return httpx.Response(200, json={"data": {"item": {"abstractZh": "摘要内容", "lead": "L"}}})
    assert run(_platform(handler).detail("fr:abc123abc123"))["abstract"] == "摘要内容"


def test_check_prompt_is_about_this_patient_and_similar_drug_items_say_so():
    items = {i["item_id"]: i for i in seed_items()}
    prof = frontier.profile_for(P)
    apa = {"item_id": "fr:apa", "title": "阿帕他胺用于高危非转移性前列腺癌的随访结果", "summary": "阿帕他胺组无转移生存更长。",
           "source": "某杂志", "url": "https://example.org/apa", "published_at": "2026-11-17T00:00:00+08:00", "topics": ["前列腺癌"]}
    frontier.upsert_items([apa])
    assert frontier.similar_drug(apa, prof)                  # same class, not his drug
    assert not frontier.similar_drug(items["fr:a01"], prof)  # names his own drug
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        system, user = body["messages"][0]["content"], body["messages"][-1]["content"]
        seen.append((system, user))
        if "JSON" in system:
            out = json.dumps({"yes": True, "similar": False, "why": "同类药"}, ensure_ascii=False)
        elif "同类的药，不是你在用的那种" in system:
            out = "研究的是一种同类的药。这说的是同类的药，不是你在用的药。证据还需要更多研究确认。"
        else:
            out = GOOD
        return httpx.Response(200, json={"choices": [{"message": {"content": out}}]})
    frontier.set_llm_transport(httpx.MockTransport(handler))
    verdict = run(frontier.llm_check(apa, prof, []))
    check_system, check_user = seen[0]
    for word in ("这位患者本人", "正在用的具体药物", "术后辅助治疗期", "控尿恢复", "拿不准就回答 false"):
        assert word in check_system
    assert "瑞维鲁胺" in check_user and "曲普瑞林" in check_user
    assert verdict["yes"] and verdict["similar"]             # flagged by the drug lists even if the model did not
    n = len(seen)
    assert run(frontier.llm_check(apa, prof, []))["similar"] and len(seen) == n   # cached
    rw = run(frontier.rewrite(apa, verdict["similar"]))
    assert any("同类" in s and "不是你" in s for s in rw["sentences"])
    assert run(frontier.rewrite(apa, True)) == rw and len(seen) == n + 1          # cached per variant
    plain = run(frontier.rewrite(apa))
    assert plain["sentences"] == [s for s in GOOD.replace("。", "。|").split("|") if s]
    # a rewrite that forgets to say so is rejected
    sents, why = frontier.validate_rewrite(GOOD, similar=True)
    assert sents is None and "similar" in why
