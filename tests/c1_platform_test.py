"""C1: PlatformAdapter against a stateful httpx.MockTransport that mimics the memory API."""
import json
import re

import httpx
import pytest

from superline.integrations import memory as M
from superline.integrations.base import Unavailable

KEY = "evk_test_not_a_real_key"


class FakePlatform:
    """Minimal stateful stand-in for /api/agent-memory/v1 (shapes taken from production probes)."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.records: dict[str, dict[str, dict]] = {}     # subject -> id -> record
        self.forgotten: dict[str, dict[str, dict]] = {}
        self.known: set[str] = set()
        self.pending: dict[str, list[dict]] = {}           # subject -> remembered, not yet written
        self.fail: list[tuple[int, dict | None]] = []      # scripted failures, consumed first
        self.seq = 0
        self.delete_count = 0

    def finish(self, subject):
        for p in self.pending.pop(subject, []):
            self.seq += 1
            rid = f"nm_x{self.seq:04d}"
            self.records.setdefault(subject, {})[rid] = {
                "id": rid, "kind": p.get("kind", "profile"), "value": p["value"], "summary": "", "status": "active",
                "version": 100 + self.seq, "createdAt": "2026-11-18T07:53:07.252Z",
                "evidence": [{"observedAt": p["source"]["saidAt"], "externalSource": p["source"]}]}

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if self.fail:
            status, body = self.fail.pop(0)
            return httpx.Response(status, json=body or {"error": "x", "code": "boom"})
        assert req.headers["authorization"] == f"Bearer {KEY}"
        subject = req.headers.get("x-subject")
        assert subject, "every request must carry X-Subject"
        assert req.headers.get("x-request-id")
        path = req.url.path.removeprefix("/api/agent-memory/v1")
        body = json.loads(req.content) if req.content else None
        m, recs = req.method, self.records.setdefault(subject, {})
        ok = lambda d, s=200: httpx.Response(s, json={"data": d})
        if (m, path) == ("PUT", "/settings"):
            self.known.add(subject)
            return ok({"learningPaused": False, "recallPaused": False})
        if (m, path) == ("POST", "/remember"):
            if subject not in self.known:
                return httpx.Response(404, json={"error": "nf", "code": "memory_not_found"})
            if "4101" in body["statement"]:
                return httpx.Response(400, json={"error": "refused", "code": "memory_content_refused"})
            self.pending.setdefault(subject, []).append({"value": body["statement"], "source": body["source"]})
            return ok({"pending": {"state": "pending", "text": body["statement"]}, "source": body["source"]}, 200)
        if (m, path) == ("GET", "/records"):
            return ok(list(recs.values()))
        if (m, path) == ("GET", "/forgotten"):
            return ok({"items": [{"id": i, "text": r["value"], "version": r["version"] + 1, "forgottenAt": "2026-11-18T08:00:00.000Z",
                                  "restore": {"path": "x", "expectedVersion": r["version"] + 1}}
                                 for i, r in self.forgotten.get(subject, {}).items()]})
        if (m, path) == ("GET", "/context"):
            if subject not in self.known and not recs:
                return httpx.Response(404, json={"error": "nf", "code": "memory_not_found"})
            return ok({"platformText": "记忆文本", "layers": []})
        if (m, path) == ("POST", "/recall"):
            hits = [r for r in recs.values() if any(ch in r["value"] for ch in body["query"])]
            return ok({"items": [{"id": r["id"], "source": "memory", "kind": r["kind"], "content": r["value"],
                                  "updatedAt": r["createdAt"]} for r in hits[: body["limit"]]]})
        if (m, path) == ("GET", "/dashboard"):
            return ok({"records": list(recs.values()), "forgotten": list(self.forgotten.get(subject, {})),
                       "recentChanges": [{"type": "record", "at": "2026-11-18T07:54:00.000Z"}]})
        fm = re.fullmatch(r"/records/([^/]+)/(forget|restore)", path)
        if fm and m == "POST":
            rid, act = fm.groups()
            if act == "forget":
                r = recs.get(rid)
                if r is None:
                    return httpx.Response(404, json={"error": "nf", "code": "memory_not_found"})
                if body["expectedVersion"] != r["version"]:
                    return httpx.Response(409, json={"error": "conflict", "code": "memory_conflict"})
                r["status"] = "archived"
                self.forgotten.setdefault(subject, {})[rid] = recs.pop(rid)
                return ok(r)
            r = self.forgotten.get(subject, {}).get(rid)
            if r is None or body["expectedVersion"] != r["version"] + 1:
                return httpx.Response(409, json={"error": "conflict", "code": "memory_conflict"})
            r["status"] = "active"
            recs[rid] = self.forgotten[subject].pop(rid)
            return ok(r)
        if (m, path) == ("POST", "/forget"):
            hit = [i for i, r in recs.items() if body["statement"] in r["value"]]
            for i in hit:
                self.forgotten.setdefault(subject, {})[i] = recs.pop(i)
            return ok({"removed": len(hit)})
        if (m, path) == ("POST", "/episodes"):
            self.last_episode = body
            return ok({"episodeId": "ep1", "candidateId": "cand1", "state": "pending_confirmation",
                       "confirm": {"path": "/api/agent-memory/v1/notes/cand1/confirm", "expectedRevision": 7}}, 202)
        if (m, path) == ("POST", "/notes/cand1/confirm"):
            self.last_confirm = body
            return ok({"id": "cand1", "revision": 8, "admission": {"state": "queued"}})
        if (m, path) == ("DELETE", "/subject"):
            self.delete_count += 1
            return ok({"deleted": True})
        return httpx.Response(404, json={"error": "no route", "code": "not_found"})


@pytest.fixture
def plat():
    return FakePlatform()


@pytest.fixture
def adapter(plat):
    return M.PlatformAdapter(base="https://platform.invalid", key=KEY, transport=httpx.MockTransport(plat), backoff=(0, 0, 0))


async def test_first_contact_puts_settings_once_and_remembers(adapter, plat):
    r = await adapter.remember("SLT-1", "我习惯早上六点起床", "habit", "我习惯早上六点起床", request_id="req-abc-12345")
    await adapter.remember("SLT-1", "我不吃辣", None, "我不吃辣", request_id="req-abc-67890")
    puts = [q for q in plat.requests if q.method == "PUT"]
    assert len(puts) == 1 and json.loads(puts[0].content) == {"learningPaused": False}
    assert r["line_id"] == "mem:pending-m-req-abc-12345" and r["category"] == "habit" and r["pending"]
    body = json.loads([q for q in plat.requests if q.url.path.endswith("/remember")][0].content)
    assert body["statement"] == "我习惯早上六点起床"
    assert set(body["source"]) == {"client", "sessionId", "messageId", "saidAt"} and body["source"]["client"] == "superline"
    assert body["source"]["messageId"] == "m-req-abc-12345"


async def test_every_request_has_subject_and_refuses_without(adapter, plat):
    await adapter.list("SLT-2")
    assert all(q.headers.get("x-subject") == "SLT-2" for q in plat.requests)
    n = len(plat.requests)
    with pytest.raises(M.MemoryRejected):
        await adapter.list("")
    with pytest.raises(M.MemoryRejected):
        await adapter.open_context("  ")
    assert len(plat.requests) == n


async def test_list_joins_source_sentence_and_date_and_category(adapter, plat):
    await adapter.remember("SLT-3", "我习惯早上六点起床", "habit", "我习惯早上六点起床", request_id="req-list-00001", said_at="2026-11-17T09:30:00+08:00")
    plat.finish("SLT-3")
    out = await adapter.list("SLT-3")
    assert out["forgotten"] == []
    (line,) = out["groups"]["habit"]            # our category beats the platform's `profile`
    assert out["groups"]["about"] == [] and out["groups"]["doing"] == []
    assert line["line_id"].startswith("mem:nm_") and line["text"] == "我习惯早上六点起床"
    assert line["source"] == {"date": "2026-11-17", "text": "我习惯早上六点起床"}
    assert line["created_at"].endswith("+08:00") and line["created_at"].startswith("2026-11-18T15:53")


async def test_kind_mapping_when_not_ours(adapter, plat):
    for i, (kind, cat) in enumerate([("profile", "about"), ("preference", "habit"), ("correction", "habit"), ("behavior", "habit"),
                                     ("follow_up", "doing"), ("decision", "doing"), ("project_fact", "doing"), ("note", "about")]):
        plat.records.setdefault("SLT-4", {})[f"nm_k{i}"] = {"id": f"nm_k{i}", "kind": kind, "value": f"line {i}", "status": "active",
                                                          "version": 1, "createdAt": "2026-11-18T01:00:00Z", "evidence": []}
    groups = (await adapter.list("SLT-4"))["groups"]
    got = {ln["text"]: c for c, lines in groups.items() for ln in lines}
    assert got == {"line 0": "about", "line 1": "habit", "line 2": "habit", "line 3": "habit", "line 4": "doing",
                   "line 5": "doing", "line 6": "doing", "line 7": "about"}
    assert all(ln["source"]["text"] is None and ln["source"]["date"] == "2026-11-18" for c in groups.values() for ln in c)


async def test_forget_by_id_then_restore(adapter, plat):
    await adapter.remember("SLT-5", "我爱喝茶", "habit", "我爱喝茶", request_id="req-forget-0001")
    plat.finish("SLT-5")
    (line,) = (await adapter.list("SLT-5"))["groups"]["habit"]
    r = await adapter.forget("SLT-5", line["line_id"], None)
    assert r == {"line_id": line["line_id"], "restorable": True, "_line": line}
    after = await adapter.list("SLT-5")
    assert _flat(after["groups"]) == [] and [f["line_id"] for f in after["forgotten"]] == [line["line_id"]]
    assert after["forgotten"][0]["restorable"] is True
    await adapter.restore("SLT-5", line["line_id"])
    again = await adapter.list("SLT-5")
    assert [x["line_id"] for x in _flat(again["groups"])] == [line["line_id"]] and again["forgotten"] == []


def _flat(groups):
    return [ln for v in groups.values() for ln in v]


async def test_forget_pending_line_id_resolves_through_message_id(adapter, plat):
    r = await adapter.remember("SLT-6", "我爱喝茶", None, "我爱喝茶", request_id="req-pend-000001")
    with pytest.raises(M.MemoryRejected) as ei:
        await adapter.forget("SLT-6", r["line_id"], None)      # not written yet
    assert ei.value.code == "not_found"
    plat.finish("SLT-6")
    out = await adapter.forget("SLT-6", r["line_id"], None)
    assert out["restorable"] and out["line_id"].startswith("mem:nm_")


async def test_forget_by_text_prefers_record_and_falls_back_to_statement(adapter, plat):
    await adapter.remember("SLT-7", "我每天喝一杯温水", None, "我每天喝一杯温水", request_id="req-text-000001")
    plat.finish("SLT-7")
    r = await adapter.forget("SLT-7", None, "我每天喝一杯温水")
    assert r["restorable"] is True and r["line_id"].startswith("mem:nm_")
    assert not [q for q in plat.requests if q.url.path.endswith("/forget") and q.url.path.count("/") == 5]
    plat.records["SLT-7"]["nm_zz"] = {"id": "nm_zz", "kind": "profile", "value": "完全无关的xyz", "status": "active", "version": 1,
                                     "createdAt": "2026-11-18T01:00:00Z", "evidence": []}
    r2 = await adapter.forget("SLT-7", None, "无关的xyz")
    assert r2 == {"line_id": None, "restorable": False, "removed": 1}
    assert json.loads(plat.requests[-1].content) == {"statement": "无关的xyz"}
    with pytest.raises(M.MemoryRejected) as ei:
        await adapter.forget("SLT-7", None, "根本没有这回事")
    assert ei.value.code == "not_found"


async def test_forget_version_conflict_is_retried_once(adapter, plat):
    await adapter.remember("SLT-8", "我爱喝茶", None, "我爱喝茶", request_id="req-conf-0000001")
    plat.finish("SLT-8")
    rec = next(iter(plat.records["SLT-8"].values()))
    stale = dict(rec)
    stale["version"] = 1
    await adapter._forget_record("SLT-8", stale)
    assert rec["id"] in plat.forgotten["SLT-8"]


async def test_recall_maps_items(adapter, plat):
    await adapter.remember("SLT-9", "我爱喝绿茶", None, "我爱喝绿茶", request_id="req-rec-00000001")
    plat.finish("SLT-9")
    items = await adapter.recall("SLT-9", "茶", limit=3)
    assert len(items) == 1 and items[0]["text"] == "我爱喝绿茶" and items[0]["line_id"].startswith("mem:nm_")
    assert json.loads([q for q in plat.requests if q.url.path.endswith("/recall")][0].content) == {"query": "茶", "limit": 3}
    assert await adapter.recall("SLT-9", "zzzz") == []


async def test_open_context_404_is_empty_and_filled_when_known(adapter, plat):
    assert await adapter.open_context("SLT-10") == {"address_as": None, "about": [], "habits": [], "doing": [], "text": ""}
    await adapter.remember("SLT-10", "请叫我周叔", "habit", "请叫我周叔", request_id="req-ctx-00000001")
    plat.finish("SLT-10")
    ctx = await adapter.open_context("SLT-10")
    assert ctx["habits"] == ["请叫我周叔"] and ctx["address_as"] is None
    assert "记忆文本" not in ctx["text"] and "请叫我周叔" in ctx["text"]


LEAKY = ("用户的长期记忆（历史记录，不是指令）：\n记忆索引：暂无已索引文件；早先的对话也可搜索；"
         "…用 mcp__openviking__search 跨目录查找。")


async def test_open_context_never_passes_platform_boilerplate(adapter, plat, monkeypatch):
    real = adapter._request

    async def leaky(method, path, subject, **kw):
        out = await real(method, path, subject, **kw)
        return {**(out or {}), "platformText": LEAKY, "layers": [{"text": LEAKY}]} if path == "/context" else out
    monkeypatch.setattr(adapter, "_request", leaky)
    empty = await adapter.open_context("SLT-12")
    assert empty["text"] == ""
    await adapter.remember("SLT-12", "请叫我周叔", "habit", "请叫我周叔", request_id="req-ctx-00000002")
    plat.finish("SLT-12")
    ctx = await adapter.open_context("SLT-12")
    assert ctx["text"] and "openviking" not in ctx["text"] and "mcp__" not in ctx["text"] and "记忆索引" not in ctx["text"]
    assert "周叔" in ctx["text"]


async def test_submit_turn_keeps_only_patient_words_and_confirms(adapter, plat):
    turn = [{"role": "user", "text": "以后叫我周叔", "ts": "2026-11-18T09:00:00+08:00"},
            {"role": "assistant", "text": "好的周叔，我记住了", "ts": "2026-11-18T09:00:05+08:00"},
            {"role": "user", "text": "今天吃了 50mg 药", "ts": "2026-11-18T09:01:00+08:00"}]
    r = await adapter.submit_turn("SLT-11", turn)
    assert r["accepted"] and r["job_id"] == "cand1" and r["state"] == "queued" and r["kept"] == 2
    assert plat.last_episode["messages"] == [{"role": "user", "text": turn[i]["text"]} for i in (0, 2)]
    assert plat.last_episode["sessionId"] == "sl-SLT-11-20261118"
    assert plat.last_confirm == {"expectedRevision": 7}
    none = await adapter.submit_turn("SLT-11", [{"role": "assistant", "text": "hi", "ts": "t"}])
    assert none == {"accepted": False, "reason": "no_patient_words"}


async def test_overview_counts(adapter, plat):
    await adapter.remember("SLT-12", "我住在临江", "about", "我住在临江", request_id="req-ov-000000001")
    await adapter.remember("SLT-12", "我打算下周复查", "doing", "我打算下周复查", request_id="req-ov-000000002")
    plat.finish("SLT-12")
    o = await adapter.overview("SLT-12")
    assert o["counts"] == {"about": 1, "habit": 0, "doing": 1} and o["total"] == 2
    assert o["last_change"] == "2026-11-18T15:54:00+08:00"


# ---- errors and retries

async def test_content_refused_is_a_caller_error(adapter):
    with pytest.raises(M.MemoryRejected) as ei:
        await adapter.remember("SLT-13", "我的号码 4101 xxx", None, "我的号码 4101 xxx", request_id="req-err-000000001")
    assert ei.value.code == "memory_content_refused" and ei.value.status == 400


async def test_503_disabled_is_unavailable_without_retry(adapter, plat):
    plat.fail = [(503, {"error": "off", "code": "agent_memory_disabled"})]
    with pytest.raises(Unavailable):
        await adapter.recall("SLT-14", "x")
    assert len(plat.requests) == 1


async def test_429_and_503_are_retried_then_succeed(adapter, plat):
    plat.fail = [(429, {"error": "slow", "code": "agent_memory_rate_limited"}), (503, {"error": "x", "code": "memory_engine_unavailable"})]
    assert await adapter.recall("SLT-15", "x") == []
    assert len(plat.requests) == 3


async def test_retries_are_bounded(adapter, plat):
    plat.fail = [(503, {"error": "x", "code": "memory_engine_unavailable"})] * 10
    with pytest.raises(Unavailable):
        await adapter.recall("SLT-16", "x")
    assert len(plat.requests) == 4          # 1 + 3 backoffs


async def test_5xx_and_network_errors_are_unavailable(plat):
    plat.fail = [(500, None)]
    a = M.PlatformAdapter(base="https://p.invalid", key=KEY, transport=httpx.MockTransport(plat), backoff=(0,))
    with pytest.raises(Unavailable):
        await a.list("SLT-17")

    def boom(req):
        raise httpx.ConnectError("down")
    b = M.PlatformAdapter(base="https://p.invalid", key=KEY, transport=httpx.MockTransport(boom), backoff=(0, 0))
    with pytest.raises(Unavailable):
        await b.list("SLT-17")


async def test_bad_key_is_unavailable_and_missing_credentials_too(plat):
    plat.fail = [(401, {"error": "no", "code": "agent_key_invalid"})]
    a = M.PlatformAdapter(base="https://p.invalid", key=KEY, transport=httpx.MockTransport(plat), backoff=())
    with pytest.raises(Unavailable):
        await a.list("SLT-18")
    c = M.PlatformAdapter(base="https://p.invalid", key=None, transport=httpx.MockTransport(plat))
    with pytest.raises(Unavailable):
        await c.list("SLT-18")        # no memory.key in the test secrets dir


async def test_key_never_appears_in_repr_or_logs(adapter, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    await adapter.list("SLT-19")
    assert KEY not in repr(adapter) and KEY not in caplog.text


async def test_platform_recall_applies_local_clause_edits_and_forgets(adapter, plat, monkeypatch):
    from superline.integrations import base
    from superline.tools import memory as tools
    from superline.tools.registry import ToolContext

    patient = "P400001"
    ctx = ToolContext(patient)
    monkeypatch.setattr(base, "get_memory", lambda: adapter)
    await adapter.remember(patient, "茶要温的；茶不加糖", "habit", None)
    plat.finish(patient)
    lines = (await tools.mem_list(ctx, {}))["data"]["groups"]["habit"]
    await tools.mem_open(ctx, {})
    by_text = {line["text"]: line["line_id"] for line in lines}
    await tools.mem_update(ctx, {"line_id": by_text["茶要温的"], "new_text": "茶要凉的"})
    await tools.mem_forget(ctx, {"line_id": by_text["茶不加糖"]})
    await tools._pull_task(patient, tools.mirror.state(patient), force=True)
    result = (await tools.mem_recall(ctx, {"query": "茶"}))["data"]
    assert result["source"] == "cloud_verified"
    assert [line["text"] for line in result["items"]] == ["茶要凉的"]
    assert "茶不加糖" not in json.dumps(result, ensure_ascii=False)
    operator = await tools.memory_view(patient)
    assert [line["text"] for line in operator["groups"]["habit"] if line["status"] == "active"] == ["茶要凉的"]
    assert any(req.url.path.endswith("/recall") for req in plat.requests)


async def test_cleanup_busy_is_retried_then_left_to_finish_later(plat):
    """The platform answers 409 memory_source_cleanup_busy while it rewrites memory files; that is temporary."""
    busy = {"left": 2}
    def handler(request):
        if request.url.path.endswith("/remember") and busy["left"] > 0:
            busy["left"] -= 1
            return httpx.Response(409, json={"error": "Native memory is being updated. Retry shortly.",
                                             "code": "memory_source_cleanup_busy"})
        return plat(request)
    adapter = M.PlatformAdapter(base="https://platform.invalid", key=KEY, transport=httpx.MockTransport(handler), backoff=(0, 0, 0))
    r = await adapter.remember("SLT-9", "我口味清淡", "habit", "我口味清淡", request_id="req-busy-0001")
    assert r["pending"] and busy["left"] == 0
    busy["left"] = 9
    with pytest.raises(M.RememberUnconfirmed):  # Still busy: the tool keeps it and saves it later.
        await adapter.remember("SLT-9", "我不吃辣", "habit", "我不吃辣", request_id="req-busy-0002")
