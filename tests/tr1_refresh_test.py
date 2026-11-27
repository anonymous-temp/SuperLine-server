"""Offline regression coverage for registry refresh recovery and diagnostics."""
import json
from datetime import datetime, timezone
from email.utils import format_datetime

import httpx
import pytest

from superline.integrations.trials_v2 import Store, refresh, screening, sources
from tests.s7_trials_test import CHICTR, NCT, study

OTHER = "NCT09000002"


class FakeTime:
    elapsed = 0.0

    def __init__(self):
        self.sleeps = []

    def monotonic(self):
        return self.elapsed

    def wall(self):
        return 1_800_000_000 + self.elapsed

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.elapsed += seconds

    def budget(self, seconds=60):
        return sources.Budget(seconds, monotonic=self.monotonic, wall=self.wall, sleep=self.sleep)


async def no_wait():
    pass


def registry(http, **kwargs):
    return sources.RegistryClient(http, "test-key", ct_queries=("first",), evimed_queries=("one",),
                                  ct_slot=no_wait, evimed_slot=no_wait, **kwargs)


async def test_detail_batches_paginate_and_distinguish_missing_from_filtered():
    requests = []
    all_ids = [f"NCT{i:08}" for i in range(1, 53)]

    def handle(req):
        assert req.url.path == "/api/v2/studies"
        params = req.url.params
        ids = params["filter.ids"].split(",")
        requests.append((ids, params.get("pageToken")))
        if len(requests) == 1:
            return httpx.Response(200, json={"studies": [study(ids[0])], "nextPageToken": "next"})
        if len(requests) == 2:
            return httpx.Response(200, json={"studies": [study(tid, status="COMPLETED") for tid in ids[2:]]})
        return httpx.Response(200, json={"studies": [study(ids[0])]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        rows, errors = await registry(http).ct_details([all_ids[0].lower(), *all_ids])
    assert [(len(ids), token) for ids, token in requests] == [(50, None), (50, "next"), (2, None)]
    assert [row["trial_id"] for row in rows] == [all_ids[0], all_ids[50]]
    assert errors == {"ctgov:detail_missing": 2}
    assert errors.samples["ctgov:detail_missing"] == [
        {"type": "missing_id", "trial_id": all_ids[1]}, {"type": "missing_id", "trial_id": all_ids[51]},
    ]


async def test_registry_result_admission_uses_structured_status_and_sites():
    first = study(NCT, title="STUDY-ID-1")
    first["protocolSection"]["conditionsModule"] = {"conditions": ["Rare condition"]}
    outside = study(OTHER)
    outside["protocolSection"]["contactsLocationsModule"]["locations"][0]["country"] = "Japan"

    def handle(request):
        assert request.url.params["query.locn"] == "China"
        return httpx.Response(200, json={"studies": [first, outside]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        found, failures = await registry(http).ct_updates(None, set())
    assert not failures
    assert set(found) == {NCT}
    assert found[NCT]["conditions"] == ["Rare condition"]


async def test_ct_retry_after_seconds_date_exponential_and_5xx():
    timer = FakeTime()
    date_header = format_datetime(datetime.fromtimestamp(timer.wall() + 7, timezone.utc), usegmt=True)
    responses = iter([
        httpx.Response(429, headers={"Retry-After": "2"}), httpx.Response(429, headers={"Retry-After": date_header}),
        httpx.Response(200, json={"studies": [], "nextPageToken": "next"}),
        httpx.Response(429), httpx.Response(503), httpx.Response(200, json={"studies": [study()]}),
    ])
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: next(responses))) as http:
        client = sources.RegistryClient(http, None, ct_queries=("first",))
        client.begin(timer.budget(), {})
        rows, errors = await client.ct_updates(None, set())
    assert list(rows) == [NCT] and not errors
    assert errors.counts == {"ctgov:query": {"http:429": 3, "http:503": 1}}
    assert timer.sleeps == pytest.approx([2, 5, 2 / 3, 4 / 3, 2])


async def test_evimed_retries_transient_errors_and_redacts_terminal_failures(tmp_db):
    timer = FakeTime()
    attempts = {0: 0, 1: 0}

    def handle(req):
        if req.method == "GET":
            return httpx.Response(200, json={"studies": []})
        source = json.loads(req.content)["registry"]
        attempts[source] += 1
        if source == 1:
            return httpx.Response(429, text="private response")
        match attempts[source]:
            case 1:
                raise httpx.ConnectError("private connection")
            case 2:
                raise httpx.ReadTimeout("private timeout")
            case 3:
                return httpx.Response(502)
        return httpx.Response(200, json={"code": 200, "data": {"list": [
            {"registrationNo": CHICTR, "title": "前列腺癌", "status": "正在进行", "registrationDate": "2024"},
            *[{"registrationNo": CHICTR, "status": ["private field"]} for _ in range(5)],
        ]}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        store = Store(tmp_db)
        report = await refresh.run(store, registry=registry(http), budget=timer.budget(),
                                   facts=[], slot="2026-11-18")
    assert store.last_daily_slot() == "2026-11-18"
    assert attempts == {0: 4, 1: 1} and timer.sleeps == [1, 2, 4]
    assert report["sources"]["evimed"]["status"] == "partial"
    assert report["errors"] == {"evimed:record": 5, "evimed:query": 1}
    assert report["error_counts"] == {
        "evimed:record": {"field:status": 5},
        "evimed:query": {"ConnectError": 1, "timeout": 1, "http:502": 1, "http:429": 1},
    }
    assert report["error_samples"]["evimed:query"] == [
        {"type": "ConnectError"}, {"type": "timeout"}, {"type": "http_status", "status": 502},
    ]
    assert len(report["error_samples"]["evimed:record"]) == 3
    assert report["error_samples"]["evimed:record"][0] == {
        "type": "validation", "field": "status", "trial_id": CHICTR,
    }
    assert "private" not in json.dumps(report)


async def test_budget_persists_registry_cursor_and_catalogue_across_runs(tmp_db):
    timer = FakeTime()
    requests = []

    def handle(req):
        if req.method == "POST":
            return httpx.Response(200, json={"code": 200, "data": {"list": []}})
        token = req.url.params.get("pageToken")
        requests.append(token)
        if token is None:
            return httpx.Response(200, json={"studies": [study()], "nextPageToken": "next"})
        if requests.count("next") == 1:
            return httpx.Response(429, headers={"Retry-After": "10"})
        return httpx.Response(200, json={"studies": [study(OTHER)]})

    store = Store(tmp_db)
    store.upsert([{"trial_id": CHICTR, "title_zh": "现有试验"}])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        first = await refresh.run(store, registry=registry(http), budget=timer.budget(5), facts=[])
        assert first["sources"]["ctgov"]["status"] == "partial"
        assert first["errors"]["ctgov:query"] == 1
        assert first["error_samples"]["ctgov:query"] == [
            {"type": "http_status", "status": 429}, {"type": "budget_exhausted", "status": 429},
        ]
        assert timer.sleeps == []
        assert store.get(NCT) and store.get(CHICTR) and not store.watermark()
        second = await refresh.run(Store(tmp_db), registry=registry(http), budget=timer.budget(), facts=[])
    assert requests[:3] == [None, "next", "next"]
    assert timer.sleeps == [10]
    assert second["sources"]["ctgov"]["status"] == "succeeded"
    assert store.get(OTHER) and store.get(CHICTR) and store.watermark()


async def test_model_validation_feedback_retries_title_and_screen(tmp_db):
    store = Store(tmp_db)
    store.upsert([sources.ct_record(study())])
    prompts = {"title": [], "screen": []}

    def handle(req):
        system, user = json.loads(req.content)["messages"]
        task = "screen" if "criteria" in json.loads(user["content"]) else "title"
        prompts[task].append(system["content"])
        if task == "title":
            result = {"title_zh": "invalid" if len(prompts[task]) == 1 else "术后训练"}
        else:
            criteria = json.loads(user["content"])["criteria"]
            result = {"what": "术后训练", "criteria": [
                {"id": c["id"], "verdict": "uncertain", "reason": "没有记录", "fact_ids": [], "needs": "病历"}
                for c in criteria
            ]}
            if len(prompts[task]) == 1:
                result["criteria"][0]["needs"] = None
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(result)}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        report = await refresh.run(store, model=screening.Model(http, "test-key"),
                                   facts={"P400001": [{"id": "age", "field": "年龄", "value": 68}]},
                                   patients=["P400001"])
    assert report["translated"] == report["assessed"] == 1
    assert report["model_calls"] == {"title": 2, "screen": 2} and not report["errors"]
    assert "title_zh:" in prompts["title"][1] and "Chinese" in prompts["title"][1]
    assert "criteria[0].needs:" in prompts["screen"][1]
    assert report["error_counts"] == {
        "model:title": {"field:title_zh": 1}, "model:screen": {"field:criteria.needs": 1},
    }


@pytest.mark.parametrize(("outcome", "label"), [(400, "http:400"), ("timeout", "timeout"), ("json", "json")])
async def test_model_terminal_failure_classification(tmp_db, outcome, label):
    store = Store(tmp_db)
    store.upsert([sources.ct_record(study())])

    def handle(req):
        if outcome == "timeout":
            raise httpx.ReadTimeout("private timeout")
        if outcome == "json":
            return httpx.Response(200, json={"choices": [{"message": {"content": "private JSON"}}]})
        return httpx.Response(outcome, text="private HTTP body")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        report = await refresh.run(store, model=screening.Model(http, "test-key"), operation="translate", facts=[])
    assert report["model_calls"] == {"title": 1}
    assert report["errors"] == {"model:title": 1}
    assert report["error_counts"] == {"model:title": {label: 1}}
    assert "private" not in json.dumps(report)


async def test_detail_budget_resume_retains_frozen_batch_and_completed_rows(tmp_db):
    timer = FakeTime()
    requests = []

    def handle(req):
        if req.method == "POST":
            rows = [{"registrationNo": tid.lower(), "title": "术后训练"} for tid in (NCT, OTHER)]
            return httpx.Response(200, json={"code": 200, "data": {
                "list": rows if json.loads(req.content)["registry"] == 1 else [],
            }})
        ids = req.url.params.get("filter.ids")
        token = req.url.params.get("pageToken")
        requests.append((ids, token))
        if ids is None:
            return httpx.Response(200, json={"studies": []})
        if token is None:
            return httpx.Response(200, json={"studies": [study(NCT)], "nextPageToken": "page"})
        if requests.count((ids, token)) == 1:
            return httpx.Response(503, headers={"Retry-After": "6"})
        return httpx.Response(200, json={"studies": [study(OTHER)]})

    store = Store(tmp_db)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        first = await refresh.run(store, registry=registry(http), budget=timer.budget(5), facts=[])
        assert first["sources"]["ctgov"]["status"] == "partial"
        assert first["errors"] == {"ctgov:detail": 1}
        assert store.get(NCT) and not store.get(OTHER)
        final = await refresh.run(store, registry=registry(http), budget=timer.budget(), facts=[])
    both = f"{NCT},{OTHER}"
    assert requests == [(None, None), (both, None), (both, "page"), (both, "page")]
    assert timer.sleeps == [6]
    assert not final["errors"] and store.get(OTHER)["sources"] == ["ctgov_api_v2", "evimed_ctgov"]


async def test_model_budget_resumes_after_cached_and_failed_trials(tmp_db):
    timer = FakeTime()
    store = Store(tmp_db)
    last = "NCT09000003"
    for index, tid in enumerate((NCT, OTHER, last), start=1):
        raw = study(tid, title=f"Prostatectomy exercise {index}")
        del raw["protocolSection"]["eligibilityModule"]
        store.upsert([sources.ct_record(raw)])
    requests = []

    def handle(req):
        if req.url.host == "clinicaltrials.gov":
            return httpx.Response(200, json={"studies": []})
        body = json.loads(req.content)
        if req.url.host == "www.evimed.com":
            return httpx.Response(200, json={"code": 200, "data": {"list": []}})
        title = json.loads(body["messages"][-1]["content"])["title_en"]
        requests.append(title)
        if title.endswith("2"):
            timer.elapsed += 6
            return httpx.Response(400)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"title_zh":"术后训练"}'}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        first = await refresh.run(store, registry=registry(http), model=screening.Model(http, "test-key"),
                                  budget=timer.budget(5), facts=[])
        assert first["translated"] == 1 and first["budget_exhausted"]
        final = await refresh.run(store, registry=registry(http), model=screening.Model(http, "test-key"),
                                  budget=timer.budget(), facts=[])
    assert requests == [f"Prostatectomy exercise {index}" for index in range(1, 4)]
    assert final["translated"] == 1 and final["errors"] == {"model:title": 1}
    assert final["error_counts"]["model:title"] == {"http:400": 1}


async def test_evimed_budget_keeps_retry_limit_across_runs(tmp_db):
    timer = FakeTime()
    slot = "2026-11-18"
    attempts = {0: 0, 1: 0}

    def handle(req):
        if req.method == "GET":
            return httpx.Response(200, json={"studies": []})
        source = json.loads(req.content)["registry"]
        attempts[source] += 1
        if source == 0:
            return httpx.Response(503)
        return httpx.Response(200, json={"code": 200, "data": {"list": []}})

    store = Store(tmp_db)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        first = await refresh.run(store, registry=registry(http), budget=timer.budget(2), facts=[], slot=slot)
        assert first["budget_exhausted"] and store.last_daily_slot() is None
        final = await refresh.run(store, registry=registry(http), budget=timer.budget(), facts=[], slot=slot)
    assert attempts == {0: 4, 1: 1} and timer.sleeps == [1, 2, 4]
    assert final["error_counts"] == {"evimed:query": {"http:503": 4}}
    assert final["sources"]["evimed"]["status"] == "partial"
    assert final["retry_pending"] and store.last_daily_slot() is None
