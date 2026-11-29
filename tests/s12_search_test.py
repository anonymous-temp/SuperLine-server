import asyncio
import json
from time import monotonic

import httpx
import pytest

from superline.config import CONFIG
from superline.integrations import frontier
from superline.tools import knowledge, news
from superline.tools.registry import ToolContext


CTX = ToolContext("P000043", None, None)
REWRITE = "研究记录了术后的恢复情况。研究人员比较了不同时间的记录。还需要更多研究来确认结果。"


@pytest.fixture
def feed(tmp_path, monkeypatch):
    from superline.ledger.seed import seed

    monkeypatch.setattr(CONFIG, "home", tmp_path)
    monkeypatch.setattr(CONFIG, "secret", lambda name: None)
    monkeypatch.setattr(frontier, "_interest_cache", {})
    seed()
    fake = frontier.FakeAdapter()
    monkeypatch.setattr(frontier, "_adapter_override", fake)
    return {row["item_id"]: row for row in fake._items()}


def model(monkeypatch, *, check_delay=0, rewrite_delay=0):
    calls = []
    active = peak = 0

    async def respond(request):
        nonlocal active, peak
        system, prompt, *_ = json.loads(request.content)["messages"]
        check = "JSON" in system["content"]
        if system["content"].startswith("Review the candidate"):
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"accepted":true}'}}]})
        calls.append((check, prompt["content"]))
        active += 1
        peak = max(active, peak)
        try:
            await asyncio.sleep(check_delay if check else rewrite_delay)
            content = '{"yes":true,"why":"涉及控尿恢复"}' if check else REWRITE
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})
        finally:
            active -= 1

    monkeypatch.setattr(frontier, "_llm_transport", httpx.MockTransport(respond))
    return calls, lambda: peak


async def test_public_search_reads_a_dated_source_without_opening_a_patient_profile(feed, monkeypatch):
    item = feed["fr:a06"]
    frontier.upsert_items([item])
    def unexpected(*args):
        pytest.fail("A cached public article needs neither a patient profile nor another service")
    monkeypatch.setattr(frontier, "profile_for", unexpected)
    monkeypatch.setattr(frontier, "adapter", unexpected)
    result = await news.news_search(CTX, {"scope": "public", "query": item["title"], "limit": 1})
    found, = result["data"]["items"]
    assert found["source"]["url"] == item["url"]
    assert found["source"]["date"] and found["personalized"] is False
    assert result["data"]["timed_out"] is False


async def test_public_search_persists_source_corrections_and_dedupes_aliases(feed, monkeypatch):
    original = feed["fr:a06"]
    frontier.upsert_items([original])
    corrected = {**original, "summary": "来源更正了研究结果。"}
    alias = {**corrected, "item_id": "fr:alias", "url": original["url"] + "#source"}

    class Search:
        async def search(self, query, limit):
            assert query == "研究结果"
            assert limit >= 2
            return [corrected, alias]

    monkeypatch.setattr(frontier, "_adapter_override", Search())
    result = await news.news_search(CTX, {"scope": "public", "query": "研究结果", "limit": 2})
    article, = result["data"]["items"]
    assert article["sentences"] == [corrected["summary"]]
    assert article["source"]["url"] == original["url"]
    assert frontier.get_item(original["item_id"])["summary"] == corrected["summary"]


async def test_public_search_marks_deadline_without_a_cached_source(feed, monkeypatch):
    class Search:
        async def search(self, query, limit):
            await asyncio.sleep(1)

    monkeypatch.setattr(frontier, "_adapter_override", Search())
    monkeypatch.setattr(frontier, "SEARCH_TIMEOUT", 0.01)
    result = await news.news_search(CTX, {"scope": "public", "query": "研究结果"})
    assert result["data"] == {"items": [], "timed_out": True}


async def test_public_topic_search_uses_upstream_results_without_profile_model(feed, monkeypatch):
    continence = {**feed["fr:a03"], "title": "前列腺癌根治术后恢复", "summary": "恢复情况比较",
                  "topics": [], "tags": ["urinary-incontinence"]}
    rows = [feed["fr:a01"], continence, feed["fr:a06"]]

    class Search:
        async def search(self, query, limit):
            assert query == "术后控尿"
            return rows[1:]

    monkeypatch.setattr(frontier, "_adapter_override", Search())
    calls, _ = model(monkeypatch)
    result = await news.news_search(CTX, {"query": "术后控尿", "scope": "public"})
    assert {item["item_id"] for item in result["data"]["items"]} == {"fr:a03", "fr:a06"}
    assert not calls
    assert result["data"]["timed_out"] is False


async def test_news_five_slow_candidates_and_warm_cache(feed, monkeypatch):
    items = [{**feed["fr:a06"], "item_id": f"fr:slow-{i}", "url": f"https://example.test/{i}",
              "title": f"前列腺癌术后控尿恢复研究 {i}"} for i in range(5)]
    frontier.upsert_items(items)
    calls, peak = model(monkeypatch, check_delay=2, rewrite_delay=2)
    args = {"query": "术后控尿", "limit": 5}
    start = monotonic()
    cold = await news.news_search(CTX, args)
    cold_elapsed = monotonic() - start
    calls_before_warm = len(calls)
    start = monotonic()
    warm = await news.news_search(CTX, args)
    warm_elapsed = monotonic() - start
    print(f"news cold={cold_elapsed:.3f}s ({len(cold['data']['items'])} rows), "
          f"warm={warm_elapsed:.3f}s ({len(warm['data']['items'])} rows), peak={peak()}")
    assert cold_elapsed < 3 and len(cold["data"]["items"]) == 5 and peak() == 10
    assert cold["data"]["timed_out"] is False
    assert warm_elapsed < 1 and warm == cold and len(calls) == calls_before_warm


async def test_news_empty_skips_model(feed, monkeypatch):
    frontier.upsert_items([feed["fr:a01"], feed["fr:a02"]])
    calls, _ = model(monkeypatch, check_delay=10, rewrite_delay=10)
    start = monotonic()
    result = await news.news_search(CTX, {"query": "支气管哮喘"})
    elapsed = monotonic() - start
    print(f"news empty={elapsed:.3f}s")
    assert elapsed < 1 and not calls and result["data"]["items"] == []
    assert result["data"]["timed_out"] is False and "没有查到相关进展" in result["say"]


@pytest.mark.parametrize("cached", [False, True])
async def test_news_deadline_returns_partial_and_cancels(feed, monkeypatch, cached):
    item = feed["fr:a03"]
    frontier.upsert_items([item, feed["fr:a06"]])
    if cached:
        model(monkeypatch)
        await frontier.llm_check(item, frontier.profile_for(CTX.patient), [])
        await frontier.rewrite(item)
    model(monkeypatch, check_delay=10, rewrite_delay=10)
    monkeypatch.setattr(frontier, "SEARCH_TIMEOUT", .08)
    result = await asyncio.wait_for(news.news_search(CTX, {"query": "盆底"}), .5)
    assert [item["item_id"] for item in result["data"]["items"]] == (["fr:a03"] if cached else [])
    assert result["data"]["timed_out"] and ("等会儿" in result["say"] or "慢" in result["say"])


def evimed(monkeypatch, response, delay=0, *, timeout=None):
    monkeypatch.setattr(knowledge, "_settings", lambda: ("https://evidence.test", "mock-key"))

    async def respond(request):
        assert request.url.path.startswith("/review/api/")
        if timeout is not None:
            assert set(request.extensions["timeout"].values()) == {timeout}
        await asyncio.sleep(delay)
        return httpx.Response(200, json={"code": 200, "data": response})

    monkeypatch.setattr(knowledge, "transport", httpx.MockTransport(respond))


def size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


@pytest.mark.parametrize(
    "handler, args, field",
    [(knowledge.guideline, {"query": "盆底训练", "limit": 10}, "text"),
     (knowledge.literature, {"query": "盆底训练", "limit": 10}, "text"),
     (knowledge.label, {"drug": "测试药物", "section": "indication"}, "indication")])
async def test_kb_dedupes_and_preserves_the_results(monkeypatch, handler, args, field):
    noise = "这是与检索无关的说明。" * 120
    matching = "盆底训练是研究考察的项目" if handler != knowledge.label else "测试药物的适应症记录"
    rows = []
    for i in range(10):
        row = {"title": f"出处标题{i}", "journal": "出处", "publisher": "出处",
               "year": 2024, "url": {"official": f"https://evidence.test/{i}"},
               "genericNames": ["测试药物"], "enterpriseName": "测试机构", "updatedAt": "2024-01-01"}
        doc_key = "guideId" if handler == knowledge.guideline else "id"
        source_field = "abstract" if handler == knowledge.literature else field
        rows += [{**row, doc_key: i, source_field: noise, "ocrRaw": noise},
                 {**row, doc_key: i, source_field: noise + "\n\n" + matching + "甲" * 340 + "。", "ocrRaw": noise}]
    response = {"nmpa": {"list": rows}} if handler == knowledge.label else {"list": rows, "total": 20}
    expected_timeout = {knowledge.guideline: 6.5, knowledge.literature: 5.5, knowledge.label: 3.5}
    evimed(monkeypatch, response, delay=.05, timeout=expected_timeout[handler])
    start = monotonic()
    result = await handler(CTX.patient, args)
    data = result["data"]
    documents = data["results"] if handler == knowledge.label else data["results"]["list"]
    print(f"{handler.__name__} elapsed={monotonic() - start:.3f}s rows={len(documents)} chars={size(documents)}")
    assert len(documents) == (5 if handler == knowledge.label else 10)
    assert len({doc["url"] for doc in documents}) == len(documents)
    assert size(documents) > 1500 and all(matching + "甲" * 340 + "。" in doc[field] for doc in documents)
    assert all(set(doc) == {"title", "source", "date", "url", field} for doc in documents)
    assert all(matching in doc[field] and "ocrRaw" not in doc for doc in documents)
    assert all(len(doc[field].split("\n\n")) <= 2 for doc in documents)
    assert data["truncated"] is (handler is knowledge.label)


@pytest.mark.parametrize("handler, args", [
    (knowledge.literature, {"query": "盆底训练"}),
    (knowledge.guideline, {"query": "盆底训练"}),
    (knowledge.label, {"drug": "测试药物"}),
])
async def test_kb_deadline_reports_timeout(monkeypatch, handler, args):
    monkeypatch.setattr(knowledge, "SEARCH_TIMEOUT", .08)
    evimed(monkeypatch, [], delay=10, timeout=.08)
    start = monotonic()
    with pytest.raises(knowledge.RuleError) as error:
        await asyncio.wait_for(handler(CTX.patient, args), .5)
    elapsed = monotonic() - start
    print(f"{handler.__name__} timeout={elapsed:.3f}s")
    assert elapsed < .5 and error.value.code == "unavailable" and error.value.retry
    assert "太慢" in str(error.value)


async def test_calendar_year_search_uses_platform_relevance_without_its_month_filter(feed, monkeypatch, wall_clock):
    from superline import clock, profile

    wall_clock.set("2026-11-29T08:00:00+08:00")

    patient = "P400001"
    profile.put(patient, "condition", {"spec_id": "other", "condition_name": "2型糖尿病"}, "patient_report")
    now = clock.real.now()
    clock_date = now.replace(month=1, day=10)
    queries = []

    def platform(request):
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"data": {}})
        queries.append(dict(request.url.params))
        rows = [
            {"id": "old-year", "titleZh": "降糖新药的临床结果", "publishedAt": clock_date.replace(year=now.year - 1).isoformat()},
            {"id": "new-drug", "titleZh": "2型糖尿病新药的临床结果", "publishedAt": clock_date.isoformat()},
        ]
        return httpx.Response(200, json={"data": {"items": [
            {**row, "url": f"https://example.test/{row['id']}", "source": {"name": "研究期刊"}} for row in rows
        ]}})

    async def no_personal_fit(*args):
        return None

    adapter = frontier.PlatformAdapter(
        transport=httpx.MockTransport(platform),
        account={"base": "https://platform.example.test", "username": "svc", "password": "test"})
    monkeypatch.setattr(frontier, "_adapter_override", adapter)
    monkeypatch.setattr(frontier, "_search_rewrite", no_personal_fit)
    try:
        result = await news.news_search(ToolContext(patient, None, None), {"query": f"2型糖尿病 新药 {now.year}"})
    finally:
        await adapter.aclose()
    article, = result["data"]["items"]
    assert article["item_id"] == "fr:new-drug" and article["personalized"] is False
    assert article["source"]["date"] == clock_date.date().isoformat()
    assert queries == [{"view": "all", "by": "published", "limit": "50", "q": "2型糖尿病 新药", "sort": "relevance"}]


async def test_free_text_condition_backfills_personal_feed_after_one_cached_hit(feed, monkeypatch):
    from superline import profile

    patient = "P400001"
    profile.put(patient, "condition", {"spec_id": "other", "condition_name": "2型糖尿病"}, "patient_report")
    prof = frontier.profile_for(patient)
    base = {**feed["fr:a06"], "summary": "对照研究公布了药物试验的随访结果。", "tags": ["prostatic-neoplasms"]}
    old = {**base, "item_id": "fr:cached-diabetes", "url": "https://example.test/cached", "title": "2型糖尿病登记数据发布"}
    new = {**base, "item_id": "fr:diabetes", "url": "https://example.test/diabetes", "title": "治疗2型糖尿病的临床研究"}
    queries = []

    class Search:
        async def search(self, query, limit):
            queries.append(query)
            return [new]

        async def recent(self, since, limit):
            return []

    model_calls, _ = model(monkeypatch)
    monkeypatch.setattr(frontier, "_adapter_override", Search())
    monkeypatch.setattr(frontier, "_interest_cache", {patient: (frontier.time.time(), [])})
    frontier.upsert_items([old])
    await frontier.llm_check(old, prof, [])
    result = await news.news_for_me(ToolContext(patient, None, None), {})
    assert {article["item_id"] for article in result["data"]["items"]} == {"fr:cached-diabetes", "fr:diabetes"}
    assert queries == ["2型糖尿病"]
    assert any(check and "随访背景：2型糖尿病" in prompt and new["title"] in prompt for check, prompt in model_calls)
    assert frontier.foryou_view("P400002") == []
