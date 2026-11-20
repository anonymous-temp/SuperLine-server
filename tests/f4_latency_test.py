import asyncio
import json
import time

import httpx
import pytest

from superline import bus, population, proxy
from superline.app import create_app
from superline.config import CONFIG
from superline.integrations import base, frontier
from superline.integrations.memory import FakeAdapter
from superline.population.counters import Counters
from superline.population.engine import Engine
from superline.tools import knowledge, memory, news, trials
from superline.tools.registry import ToolContext, ToolError
from tests.c2_frontier_test_support import deepseek_transport
from tests.s1_support import DEVICE, OPERATOR, PATIENT, call, client, s1_home


CTX = ToolContext(patient=PATIENT, request_id="f4-test-request")


async def _call(http, name, args=None):
    response = await http.post("/mcp", headers=DEVICE, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": args or {}},
    })
    assert response.status_code == 200
    return response.json()["result"]["structuredContent"]


async def test_clock_accepts_before_replay_and_serves_reads(s1_home, monkeypatch):
    service = create_app()
    entered, release, processed, finished = (asyncio.Event() for _ in range(4))
    advance_span = population._span
    ordinary = Engine.ordinary

    async def gated_span(state, start, end):
        entered.set()
        await release.wait()
        await advance_span(state, start, end)

    def slow_chunk(engine, indexes, rolls, times):
        ordinary(engine, indexes, rolls, times)
        time.sleep(.01)
        processed.set()

    def observe(event):
        if event["kind"] == "system.clock":
            finished.set()

    async with service.router.lifespan_context(service), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=service), base_url="http://test"
    ) as http:
        proposal = await _call(http, "booking_propose", {
            "request_id": "f4-booking-propose", "items": [{"service": "lab", "date": "2026-11-19", "time": "07:30"}],
        })
        ref = proposal["data"]["proposal_id"]
        consent = await http.post("/app/v1/confirm", headers=DEVICE, json={
            "kind": "proposal", "ref": ref, "decision": "confirm",
        })
        booking = await _call(http, "booking_submit", {"proposal_id": ref, "request_id": "f4-booking-submit",
                                                       "confirm_token": consent.json()["confirm_token"]})
        assert booking["ok"]
        before = await http.get("/app/v1/inbox?wait=0", headers=DEVICE)
        assert all(m["kind"] != "lab_result" for m in before.json()["messages"])
        unsubscribe = bus.subscribe(observe)
        monkeypatch.setattr(population, "_span", gated_span)
        monkeypatch.setattr(Engine, "ordinary", slow_chunk)
        try:
            start = time.monotonic()
            reply = await asyncio.wait_for(http.post("/api/v1/clock", headers=OPERATOR, json={"advance_days": 2}), 2)
            assert time.monotonic() - start < 2
            assert reply.status_code == 202 and reply.json()["today"] == "2026-11-20"
            await asyncio.wait_for(entered.wait(), 1)
            assert not finished.is_set()
            start = time.monotonic()
            health, facts = await asyncio.wait_for(asyncio.gather(
                http.get("/healthz"), _call(http, "ledger_query", {"point": "x_tpsa", "since": "2026-11-19"}),
            ), 1)
            assert time.monotonic() - start < 1
            assert health.json()["ok"] and facts["ok"]
            assert facts["data"]["facts"] == []
            inbox = await http.get("/app/v1/inbox?wait=0", headers=DEVICE)
            reports = [m for m in inbox.json()["messages"] if m["kind"] == "lab_result"]
            assert not reports
            busy = await http.post("/api/v1/clock", headers=OPERATOR, json={"advance_days": 1})
            assert busy.status_code == 409 and not finished.is_set()
            release.set()
            await asyncio.wait_for(processed.wait(), 1)
            start = time.monotonic()
            health, result = await asyncio.wait_for(asyncio.gather(http.get("/healthz"), _call(http, "scale_due")), 1)
            assert time.monotonic() - start < 1
            assert health.json()["ok"] and result["ok"] and not finished.is_set()
        finally:
            release.set()
            try:
                await asyncio.wait_for(finished.wait(), 25)
            finally:
                unsubscribe()
        state = population.get_state()
        full = Counters(state.arrays)
        assert full.levels == state.counters.levels
        assert full.moments == state.counters.moments
        complete = next(e for e in reversed(bus.recent()) if e["kind"] == "system.clock")
        assert complete["data"]["to"] <= reply.json()["sim_time"] <= complete["sim_time"]


async def test_schedule_reads_preferences_without_waiting_for_platform(s1_home, monkeypatch):
    class SlowMemory(FakeAdapter):
        async def list(self, subject):
            await asyncio.sleep(10)
            return await super().list(subject)

    adapter = SlowMemory()
    monkeypatch.setattr(base, "get_memory", lambda: adapter)
    service = create_app()
    async with service.router.lifespan_context(service), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=service), base_url="http://test"
    ) as http:
        start = time.monotonic()
        result = await asyncio.wait_for(_call(http, "sched_constraints"), .5)
        assert time.monotonic() - start < .5
        assert result["ok"] and result["data"]["preferences"] == [] and result["data"]["services"]


async def test_open_context_reuses_patient_context_and_invalidates_on_writes(monkeypatch):
    class ObservedMemory(FakeAdapter):
        openings = []
        slow = False

        async def open_context(self, subject):
            self.openings.append(subject)
            if self.slow:
                await asyncio.sleep(10)
            return await super().open_context(subject)

    adapter = ObservedMemory()
    monkeypatch.setattr(base, "get_memory", lambda: adapter)
    assert not (await memory.open_context(PATIENT))[0]["habits"]
    adapter.slow = True
    assert not (await asyncio.wait_for(memory.open_context(PATIENT), .5))[0]["habits"]
    assert adapter.openings == [PATIENT]
    adapter.slow = False
    other = ToolContext(patient="P000044", request_id=None)
    await memory.open_context(other.patient)
    remembered = await memory.mem_remember(CTX, {"text": "他习惯早上喝温水", "category": "habit"})
    assert (await memory.open_context(PATIENT))[0]["habits"]
    await memory.mem_forget(CTX, {"line_id": remembered["data"]["line_id"]})
    assert not (await memory.open_context(PATIENT))[0]["habits"]
    assert adapter.openings == [PATIENT, "P000044", PATIENT, PATIENT]


async def test_expired_context_returns_stale_while_slow_platform_refreshes(monkeypatch):
    class SlowRefresh(FakeAdapter):
        openings = 0

        async def open_context(self, subject):
            self.openings += 1
            if self.openings > 1:
                await asyncio.sleep(10)
            return await super().open_context(subject)

    adapter = SlowRefresh()
    now = 1000.0
    monkeypatch.setattr(base, "get_memory", lambda: adapter)
    monkeypatch.setattr(memory, "monotonic", lambda: now)
    monkeypatch.setattr(memory, "PLATFORM_TIMEOUT", .04)
    original = await memory.open_context(PATIENT)
    now += 119
    assert await memory.open_context(PATIENT) == original
    assert adapter.openings == 1
    now += 2
    assert (await asyncio.wait_for(memory.open_context(PATIENT), .02))[0] == original[0]
    await asyncio.sleep(.06)
    assert adapter.openings == 2
    now += 1000
    with pytest.raises(memory.PlatformTimeout):
        await memory.open_context(PATIENT)


async def test_mem_forget_prevents_an_inflight_refresh_from_restoring_old_context(monkeypatch):
    started, release, returned = (asyncio.Event() for _ in range(3))

    class SnapshotMemory(FakeAdapter):
        openings = 0

        async def open_context(self, subject):
            snapshot = await super().open_context(subject)
            self.openings += 1
            if self.openings == 2:
                started.set()
                await release.wait()
                returned.set()
            return snapshot

    adapter = SnapshotMemory()
    now = 1000.0
    monkeypatch.setattr(base, "get_memory", lambda: adapter)
    monkeypatch.setattr(memory, "monotonic", lambda: now)
    result = await memory.mem_remember(CTX, {"text": "他喜欢早上散步", "category": "habit"})
    assert (await memory.open_context(PATIENT))[0]["habits"]
    now += 121
    assert (await memory.open_context(PATIENT))[0]["habits"]
    await asyncio.wait_for(started.wait(), 1)
    try:
        await memory.mem_forget(CTX, {"line_id": result["data"]["line_id"]})
        assert not (await memory.open_context(PATIENT))[0]["habits"]
    finally:
        release.set()
        await asyncio.wait_for(returned.wait(), 1)
    assert not (await memory.open_context(PATIENT))[0]["habits"]
    assert adapter.openings == 3


@pytest.mark.parametrize(("name", "args"), [
    ("mem_open", {}), ("mem_list", {}), ("mem_recall", {"query": "散步"}),
    ("mem_remember", {"text": "他喜欢散步"}), ("mem_forget", {"text": "他喜欢散步"}),
])
async def test_memory_tools_bound_platform_awaits(name, args, monkeypatch, s1_home):
    class SlowMemory:
        async def wait(self, *args, **kwargs):
            await asyncio.sleep(10)

        open_context = list = recall = remember = forget = wait

    adapter = SlowMemory()
    monkeypatch.setattr(base, "get_memory", lambda: adapter)
    monkeypatch.setattr(memory, "PLATFORM_TIMEOUT", .02)
    monkeypatch.setattr(memory, "WRITE_TIMEOUT", .02)
    monkeypatch.setattr(memory, "SAVE_RETRY_ATTEMPTS", 0)
    if name == "mem_remember":
        # A timed-out write may still complete on the platform (idempotent by request id): report "saving", not failure.
        try:
            result = await asyncio.wait_for(memory.HANDLERS[name](CTX, args), .5)
        except ToolError as exc:
            assert exc.code == "unavailable"
        else:
            assert result["data"]["status"] == "saving"
        return
    if name in ("mem_open", "mem_recall"):
        result = await asyncio.wait_for(memory.HANDLERS[name](CTX, args), .5)
        assert result["data"]["syncing"]
        await memory.close_context_cache()
        return
    with pytest.raises(ToolError) as exc:
        await asyncio.wait_for(memory.HANDLERS[name](CTX, args), .5)
    assert exc.value.code == "unavailable"


def test_match_start_bounds_adapter_wait(client, monkeypatch):
    class SlowMatching:
        async def start(self, *args, **kwargs):
            await asyncio.sleep(10)

    monkeypatch.setattr(trials, "adapter", SlowMatching)
    monkeypatch.setattr(trials, "START_TIMEOUT", .02)
    trial_id = "NCT04972669"
    consent = client.post("/app/v1/confirm", headers=DEVICE,
                          json={"kind": "trial", "ref": trial_id, "decision": "confirm"})
    start = time.monotonic()
    result = call(client, "trial_match_start", {"trial_id": trial_id, "request_id": "f4-match-start",
                                               "confirm_token": consent.json()["confirm_token"]})
    assert time.monotonic() - start < 1
    assert result["error"]["code"] == "unavailable"


def test_evidence_search_bounds_total_response_time(client, monkeypatch):
    async def slow(request):
        await asyncio.sleep(10)
        return httpx.Response(200, json={"code": 200, "data": []})

    monkeypatch.setattr(knowledge, "_settings", lambda: ("https://example.org", "test"))
    monkeypatch.setattr(knowledge, "transport", httpx.MockTransport(slow))
    monkeypatch.setattr(knowledge, "SEARCH_TIMEOUT", .02)
    start = time.monotonic()
    result = call(client, "kb_literature", {"query": "术后随访"})
    assert time.monotonic() - start < 1 and result["error"]["code"] == "unavailable"


@pytest.mark.parametrize("slow_step", ["search", "rewrite"])
async def test_news_search_local_cache_and_timeout_fallback(s1_home, monkeypatch, slow_step):
    from superline import clock
    from superline.ledger.seed import seed

    clock.init(CONFIG.start)
    seed()
    fake = frontier.FakeAdapter()
    local, extra = (await fake.search("盆底", 2))[:2]
    frontier.upsert_items([local])

    class SlowMemory:
        async def recall(self, *args):
            await asyncio.sleep(10)

    monkeypatch.setattr("superline.integrations.get_memory", SlowMemory)
    monkeypatch.setattr(frontier, "_interest_cache", {})
    monkeypatch.setattr(frontier, "_llm_transport", deepseek_transport())
    assert (await frontier.llm_check(local, frontier.profile_for(PATIENT), []))["yes"]
    assert await frontier.rewrite(local)

    searches, model_calls = [], []

    class Platform:
        async def search(self, query, limit):
            searches.append(query)
            if slow_step == "search":
                await asyncio.sleep(10)
            return [local, extra]

    async def slow_model(request):
        messages = json.loads(request.content)["messages"]
        if "JSON" in messages[0]["content"]:
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"yes":true}'}}]})
        model_calls.append(request)
        await asyncio.sleep(10)
        return httpx.Response(503)

    monkeypatch.setattr(frontier, "_adapter_override", Platform())
    monkeypatch.setattr(frontier, "_llm_transport", httpx.MockTransport(slow_model))
    monkeypatch.setattr(frontier, "SEARCH_TIMEOUT", .08)
    args = {"query": "盆底"}
    cached = await asyncio.wait_for(news.news_search(CTX, {**args, "limit": 1}), .04)
    assert [i["item_id"] for i in cached["data"]["items"]] == [local["item_id"]]
    assert not searches and not model_calls
    partial = await asyncio.wait_for(news.news_search(CTX, {**args, "limit": 2}), .5)
    assert [i["item_id"] for i in partial["data"]["items"]] == [local["item_id"]]
    assert searches == ["盆底"] and bool(model_calls) == (slow_step == "rewrite")


@pytest.mark.parametrize("stream", [False, True])
def test_proxy_audits_only_upstream_error_identifiers(client, monkeypatch, stream):
    secret = CONFIG.secret
    monkeypatch.setattr(CONFIG, "secret", lambda name: "sk-f4-unit-key" if name == "deepseek.key" else secret(name))

    def upstream(request):
        return httpx.Response(400, json={"error": {"type": "invalid_request_error", "code": "bad_request",
                                                   "message": "raw reply with sk-f4-unit-key"}, "private": "body marker"})

    monkeypatch.setattr(proxy, "transport", httpx.MockTransport(upstream))
    result = client.post("/v1/chat/completions", headers=DEVICE, json={"stream": stream, "messages": []})
    assert result.status_code == 400
    lines = (CONFIG.home / "logs" / "superline.log").read_text()
    last = [json.loads(line) for line in lines.splitlines() if '"kind": "model_call"' in line][-1]
    assert (last["status"], last["error_type"], last["error_code"]) == (400, "invalid_request_error", "bad_request")
    assert all(text not in lines and text not in result.text for text in ("raw reply", "sk-f4-unit-key", "body marker"))


@pytest.mark.parametrize("case", ["slow", "credential"])
def test_proxy_error_logging_tolerates_slow_or_unsafe_fields(client, monkeypatch, case):
    secret = CONFIG.secret
    key = "sk-f4-unit-key"
    monkeypatch.setattr(CONFIG, "secret", lambda name: key if name == "deepseek.key" else secret(name))
    monkeypatch.setattr(proxy, "ERROR_READ_TIMEOUT", .02)

    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            await asyncio.sleep(10)
            yield b"{}"

    def upstream(request):
        if case == "slow":
            return httpx.Response(400, stream=SlowBody())
        return httpx.Response(400, json={"error": {"type": key, "code": 123}})

    monkeypatch.setattr(proxy, "transport", httpx.MockTransport(upstream))
    start = time.monotonic()
    result = client.post("/v1/chat/completions", headers=DEVICE, json={"stream": True, "messages": []})
    assert time.monotonic() - start < 1 and result.status_code == 400
    lines = (CONFIG.home / "logs" / "superline.log").read_text()
    audit = [json.loads(line) for line in lines.splitlines() if '"kind": "model_call"' in line][-1]
    assert audit["status"] == 400 and "error_type" not in audit and key not in lines
    assert audit.get("error_code") == (123 if case == "credential" else None)


def test_cli_configures_uvicorn_keep_alive(monkeypatch):
    import uvicorn

    from superline.__main__ import main

    options = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: options.update(kwargs))
    assert main(["superline", "serve"]) == 0
    assert options["timeout_keep_alive"] == 75
