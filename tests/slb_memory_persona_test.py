import asyncio
import json
from time import monotonic

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route

from superline import auth, clock, db, hospital, ids, ledger, pages, population
from superline.appapi import admin, bootstrap
from superline.config import CONFIG
from superline.integrations import base
from superline.integrations.memory import PlatformAdapter
from superline.tools.registry import ToolError
from superline.tools import memory
from superline.tools.registry import ToolContext


PATIENT = "P000043"
PATH = "/m/api/memory"
OPERATOR = {"Cookie": "sl_op=slb-test"}


class Platform:
    def __init__(self):
        self.calls = []
        self.subjects = {PATIENT: {}, "P000044": {"other": {"id": "other"}}}
        self.read_gate = None
        self.delete_gate = None
        self.delete_started = asyncio.Event()
        self.fail_read = False
        self.fail_delete = False
        self.remember_gate = None
        self.pending_receipts = {}

    def seed(self, record_id, text, *, evidence=None):
        self.subjects[PATIENT][record_id] = {
            "id": record_id, "value": text, "kind": "preference", "status": "active",
            "version": 1, "createdAt": clock.iso(), "evidence": evidence or [],
        }

    async def handle(self, request):
        assert request.headers["Authorization"] == "Bearer test-platform"
        patient = request.headers["X-Subject"]
        assert patient == PATIENT
        path = request.url.path.removeprefix("/api/agent-memory/v1")
        method = request.method
        self.calls.append((method, path))
        records = self.subjects.get(patient, {})
        if path == "/records":
            snapshot = [dict(row) for row in records.values() if row["status"] == "active"]
            if self.read_gate is not None:
                async with asyncio.timeout(30):
                    await self.read_gate.wait()
            if self.fail_read:
                return httpx.Response(503, json={"code": "memory_index_timeout", "error": "index timed out"})
            data = snapshot
        elif path == "/forgotten":
            data = {"items": [{"id": row["id"], "text": row["value"],
                               "restore": {"expectedVersion": row["version"]}}
                              for row in records.values() if row["status"] == "archived"]}
        elif (method, path) == ("PUT", "/settings"):
            self.subjects.setdefault(patient, {})
            data = {"learningPaused": False, "recallPaused": False}
        elif (method, path) == ("POST", "/remember"):
            if patient not in self.subjects:
                return httpx.Response(404, json={"code": "memory_not_found"})
            body = json.loads(request.content)
            source = body["source"]
            previous = self.pending_receipts.setdefault(source["messageId"], body)
            assert previous == body
            if self.remember_gate is not None:
                await self.remember_gate.wait()
            data = {"pending": {"state": "pending"}}
        elif (method, path) == ("DELETE", "/subject"):
            self.delete_started.set()
            if self.delete_gate is not None:
                await self.delete_gate.wait()
            if self.fail_delete:
                return httpx.Response(503, json={"code": "memory_engine_unavailable"})
            data = {"deleted": self.subjects.pop(patient, None) is not None}
        elif method == "POST" and path.startswith("/records/"):
            _, _, record_id, action = path.split("/")
            row = records[record_id]
            assert json.loads(request.content)["expectedVersion"] == row["version"]
            row["status"] = "archived" if action == "forget" else "active"
            row["version"] += 1
            data = row
        else:
            raise AssertionError((method, path))
        return httpx.Response(200, json={"data": data})

    def materialize(self, record_id, message_id):
        receipt = self.pending_receipts[message_id]
        self.seed(record_id, receipt["statement"], evidence=[{"externalSource": receipt["source"]}])


@pytest.fixture
async def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(CONFIG, "home", tmp_path)
    monkeypatch.setattr(auth, "_devices", lambda: {"slb-phone": PATIENT})
    monkeypatch.setattr(auth, "operator_token", lambda: "slb-test")
    clock.init("2026-11-18T08:00:00+08:00")
    platform = Platform()
    adapter = PlatformAdapter("https://memory.test", "test-platform",
                              transport=httpx.MockTransport(platform.handle), backoff=())
    monkeypatch.setattr(base, "get_memory", lambda: adapter)
    app = Starlette(routes=[*pages.routes(), *admin.routes(), Route("/app/v1/bootstrap", bootstrap)])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        client.cookies.set("sl_page", auth.mint_page_token(PATIENT, device_token="slb-phone"))
        yield client, platform
    await memory.close_context_cache()
    await adapter.aclose()
    await population._shutdown()
    db.close_all()


async def until(read, condition):
    async with asyncio.timeout(2):
        while True:
            value = await read()
            if condition(value):
                return value
            await asyncio.sleep(.005)


def lines(response):
    return [line for group in response.json()["groups"].values() for line in group]


async def test_concurrent_memory_pages_return_before_one_platform_pull(setup):
    client, platform = setup
    saved = await memory.remember_line(PATIENT, "爱喝热茶", "habit", None)
    platform.materialize("tea", saved["message_id"])
    platform.seed("walk", "喜欢散步")
    platform.read_gate = asyncio.Event()

    reads = [asyncio.create_task(client.get(PATH)) for _ in range(8)]

    async def read_started():
        return platform.calls.count(("GET", "/records"))

    await until(read_started, bool)
    responses = await asyncio.wait_for(asyncio.gather(*reads), timeout=1)
    for loading in responses:
        assert loading.json()["syncing"]
        assert [row["text"] for row in lines(loading)] == ["爱喝热茶"]
    assert (await client.get(PATH + "?poll=1")).json()["syncing"]
    platform.read_gate.set()
    fresh = await until(lambda: client.get(PATH + "?poll=1"), lambda response: not response.json()["syncing"])
    assert {row["line_id"] for row in lines(fresh)} == {"mem:tea", "mem:walk"}
    assert all(not row.get("pending") for row in lines(fresh))
    assert fresh.json()["synced_at"].endswith("+08:00")
    assert platform.calls.count(("GET", "/records")) == 1
    assert platform.calls.count(("GET", "/forgotten")) == 1


async def test_background_warmup_preserves_mirror_on_platform_error(setup):
    client, platform = setup
    platform.seed("old", "喜欢早上散步")
    await memory.warm_memory()
    fresh = await until(lambda: client.get(PATH + "?poll=1"), lambda response: not response.json()["syncing"])
    assert [row["line_id"] for row in lines(fresh)] == ["mem:old"]
    platform.fail_read = True
    memory.refresh_memory(PATIENT, force=True)
    failed = await until(lambda: client.get(PATH + "?poll=1"), lambda response: not response.json()["syncing"])
    assert failed.is_success
    assert [row["line_id"] for row in lines(failed)] == ["mem:old"]
    assert failed.json()["synced_at"] == fresh.json()["synced_at"]
    assert failed.json()["error"]["message"] == "这页没打开"
    records_calls = platform.calls.count(("GET", "/records"))
    assert (await client.get(PATH)).json()["syncing"]
    failed_again = await until(lambda: client.get(PATH + "?poll=1"), lambda response: not response.json()["syncing"])
    assert failed_again.json()["error"] == failed.json()["error"]
    assert platform.calls.count(("GET", "/records")) == records_calls + 1


async def test_mirror_timeout_stops_polling_state_and_keeps_snapshot(setup, monkeypatch):
    client, platform = setup
    platform.seed("walk", "喜欢散步")
    await client.get(PATH)
    await until(lambda: client.get(PATH + "?poll=1"), lambda response: not response.json()["syncing"])
    monkeypatch.setattr(memory, "MIRROR_TIMEOUT", .04)
    platform.read_gate = asyncio.Event()
    memory.refresh_memory(PATIENT, force=True)
    result = await until(lambda: client.get(PATH + "?poll=1"), lambda response: not response.json()["syncing"])
    assert not result.json()["syncing"]
    assert [row["line_id"] for row in lines(result)] == ["mem:walk"]
    assert result.json()["error"]["code"] == "unavailable"
    assert platform.calls.count(("GET", "/records")) == 2


async def test_tool_pending_save_retry_and_page_edit_forget_restore_write_through(setup, monkeypatch):
    client, platform = setup
    platform.remember_gate = asyncio.Event()
    monkeypatch.setattr(memory, "REMEMBER_WRITE_TIMEOUT", .025)
    monkeypatch.setattr(memory, "SAVE_RETRY_EVERY", .01)
    result = await memory.mem_remember(ToolContext(PATIENT, "slb-save-retry"), {"text": "喜欢早上散步"})
    assert result["data"]["status"] == "saving"
    saving = await client.get(PATH)
    assert [(row["text"], row["pending"]) for row in lines(saving)] == [("喜欢早上散步", True)]
    platform.remember_gate.set()
    await until(lambda: client.get(PATH),
                lambda response: any(row["line_id"] == "mem:pending-m-slb-save-retry" for row in lines(response)))
    assert platform.calls.count(("POST", "/remember")) == 2

    platform.materialize("walk", "m-slb-save-retry")
    memory.refresh_memory(PATIENT, force=True)
    await until(lambda: client.get(PATH + "?poll=1"), lambda response: any(row["line_id"] == "mem:walk" for row in lines(response)))
    edited = await client.post(PATH + "/edit", json={
        "line_id": "mem:walk", "text": "喜欢傍晚散步", "category": "habit"})
    assert edited.is_success, edited.text
    after_edit = await client.get(PATH)
    assert [row["text"] for row in lines(after_edit)] == ["喜欢傍晚散步"]
    assert [row["line_id"] for row in after_edit.json()["forgotten"]] == ["mem:walk"]
    restored = await client.post(PATH + "/restore", json={"line_id": "mem:walk"})
    assert restored.is_success, restored.text
    assert {row["text"] for row in lines(await client.get(PATH))} == {"喜欢早上散步", "喜欢傍晚散步"}
    assert (await client.post(PATH + "/forget", json={"line_id": "mem:walk"})).is_success
    after_forget = await client.get(PATH)
    assert [row["text"] for row in lines(after_forget)] == ["喜欢傍晚散步"]
    assert [row["line_id"] for row in after_forget.json()["forgotten"]] == ["mem:walk"]


async def test_snapshot_started_before_forget_cannot_put_line_back(setup):
    client, platform = setup
    platform.seed("walk", "喜欢散步")
    await client.get(PATH)
    await until(lambda: client.get(PATH + "?poll=1"), lambda response: bool(lines(response)))
    platform.read_gate = asyncio.Event()
    memory.refresh_memory(PATIENT, force=True)
    async def read_started():
        return platform.calls.count(("GET", "/records"))

    await until(read_started, lambda count: count == 2)
    # Keep the first list response suspended while allowing the write's version lookup through.
    gate, platform.read_gate = platform.read_gate, None
    forgot = await client.post(PATH + "/forget", json={"line_id": "mem:walk"})
    assert forgot.is_success
    gate.set()
    data = await until(lambda: client.get(PATH + "?poll=1"), lambda response: not response.json()["syncing"])
    assert lines(data) == []
    assert [row["line_id"] for row in data.json()["forgotten"]] == ["mem:walk"]


async def test_forget_keeps_other_records_extracted_from_same_statement(setup):
    client, platform = setup
    saved = await memory.remember_line(PATIENT, "喜欢散步和听戏", "habit", None)
    message_id = saved["message_id"]
    platform.materialize("walk", message_id)
    platform.materialize("opera", message_id)
    await client.get(PATH)
    await until(lambda: client.get(PATH + "?poll=1"), lambda response: not response.json()["syncing"])

    assert (await client.post(PATH + "/forget", json={"line_id": "mem:walk"})).is_success
    result = await client.get(PATH)
    assert [row["line_id"] for row in lines(result)] == ["mem:opera"]
    assert [row["line_id"] for row in result.json()["forgotten"]] == ["mem:walk"]


async def poll_reset(client, expected):
    return await until(lambda: client.get(f"/admin/reset/status?patient={PATIENT}", headers=OPERATOR),
                       lambda response: expected in response.text)


@pytest.mark.parametrize("outcome", ["success", "failure", "slow"])
async def test_admin_reset_clears_local_and_platform_or_reports_failure(setup, outcome):
    client, platform = setup
    hospital.init()
    ledger.init()
    platform.seed("old", "喜欢早上散步")
    await memory.remember_line(PATIENT, "喜欢听戏", None, None)
    await until(lambda: client.get(PATH + "?poll=1"), lambda response: not response.json()["syncing"])
    ledger.add_fact(PATIENT, "x_note", "临时随访记录", str(clock.today()), "doc", request_id="slb-reset-fact")
    if outcome == "failure":
        platform.fail_delete = True
    elif outcome == "slow":
        platform.delete_gate = asyncio.Event()

    assert (await client.get("/admin/reset/status")).status_code == 401
    assert (await client.post("/admin/reset/retry")).status_code == 401
    started = monotonic()
    response = await asyncio.wait_for(client.post(f"/admin/patients/{PATIENT}/reseed", headers=OPERATOR, json={"seed": None}), 10)
    elapsed = monotonic() - started
    print(f"Admin reset ({outcome}) returned in {elapsed:.3f} s")
    assert elapsed < 10
    assert response.is_success
    assert ledger.latest(PATIENT, "x_note") is None
    assert lines(await client.get(PATH)) == []
    if outcome == "slow":
        pending = await poll_reset(client, "正在清除平台记忆")
        assert "/admin/reset/status" in pending.headers["Refresh"]
        assert "old" in platform.subjects[PATIENT]
        with pytest.raises(ToolError, match="暂时打不开"):
            await memory.remember_line(PATIENT, "喜欢喝茶", None, None)
        await asyncio.wait_for(platform.delete_started.wait(), 1)
        assert platform.calls.count(("DELETE", "/subject")) == 1
        platform.delete_gate.set()
    if outcome == "failure":
        failed = await poll_reset(client, "平台记忆没清掉")
        assert "memory_engine_unavailable" in failed.text
        assert "再试一次清平台记忆" in failed.text
        assert "old" in platform.subjects[PATIENT]
        assert lines(await client.get(PATH)) == []
        platform.fail_delete = False
        assert (await client.post("/admin/reset/retry", headers=OPERATOR, data={"patient": PATIENT})).is_success
    await poll_reset(client, "平台记忆已清除")
    assert PATIENT not in platform.subjects
    assert "other" in platform.subjects["P000044"]
    assert not db.connect().execute("SELECT 1 FROM memory_sources WHERE patient=?", (PATIENT,)).fetchone()
    assert lines(await client.get(PATH)) == []
    saved = await memory.remember_line(PATIENT, "喜欢下棋", None, None)
    assert saved["line_id"].startswith("mem:")
    assert [(method, path) for method, path in platform.calls if method in ("PUT", "POST")][-2:] == [
        ("PUT", "/settings"), ("POST", "/remember")]


async def test_persona_uses_one_native_confirmation(setup):
    client, _ = setup
    response = await client.get("/app/v1/bootstrap", headers={"Authorization": "Bearer slb-phone"})
    persona = response.json()["assistant"]["persona_prompt"]
    assert "确认卡" in persona and "聊天里不再追问" in persona and "不同意就停下" in persona


async def test_mem_tools_use_mirror_during_platform_timeout(setup, monkeypatch):
    client, platform = setup
    platform.seed("tea", "喜欢喝热茶")
    await client.get(PATH)
    synced = await until(lambda: client.get(PATH + "?poll=1"), lambda response: not response.json()["syncing"])
    platform.read_gate = asyncio.Event()
    monkeypatch.setattr(memory, "MIRROR_TIMEOUT", .4)
    memory.refresh_memory(PATIENT, force=True)
    ctx = ToolContext(PATIENT, None)
    started = monotonic()
    opened = await asyncio.wait_for(memory.mem_open(ctx, {}), .3)
    elapsed = (monotonic() - started) * 1000
    print(f"mem_open with a blocked platform: {elapsed:.2f} ms")
    assert opened["data"]["habits"] == ["喜欢喝热茶"]
    assert opened["data"]["syncing"] and opened["as_of"] == synced.json()["synced_at"]
    recalled = await asyncio.wait_for(memory.mem_recall(ctx, {"query": "热茶"}), .3)
    assert recalled["data"]["items"][0]["line_id"] == "mem:tea"
    assert recalled["data"]["syncing"] and elapsed < 300
    failed = await until(lambda: client.get(PATH + "?poll=1"), lambda response: not response.json()["syncing"])
    assert failed.json()["error"]["code"] == "unavailable"
    retry = await memory.mem_open(ctx, {})
    assert retry["data"]["habits"] == ["喜欢喝热茶"] and not retry["data"]["syncing"]
    # The list is told from the same mirror when the platform does not answer, and says where it came from.
    monkeypatch.setattr(memory, "PLATFORM_TIMEOUT", .2)
    listed = await asyncio.wait_for(memory.mem_list(ctx, {}), 2)
    assert [line["text"] for line in listed["data"]["groups"]["habit"]] == ["喜欢喝热茶"]
    assert listed["data"]["source"] == "local" and listed["warnings"]


async def test_memory_page_reopening_checks_the_platform_again(setup):
    client, platform = setup
    platform.seed("walk", "喜欢散步")
    assert not (await client.get(PATH + "?poll=1")).json()["syncing"]
    assert not platform.calls
    assert (await client.get(PATH)).json()["syncing"]
    fresh = await until(lambda: client.get(PATH + "?poll=1"), lambda response: not response.json()["syncing"])
    assert [line["line_id"] for line in lines(fresh)] == ["mem:walk"]
    platform.seed("tea", "喜欢喝茶")
    assert (await client.get(PATH)).json()["syncing"]
    fresh = await until(lambda: client.get(PATH + "?poll=1"), lambda response: not response.json()["syncing"])
    assert {line["line_id"] for line in lines(fresh)} == {"mem:walk", "mem:tea"}
    assert platform.calls.count(("GET", "/records")) == 2


async def test_bootstrap_serves_xiaoyin_greeting(setup):
    client, _ = setup
    reply = await client.get("/app/v1/bootstrap", headers={"Authorization": "Bearer slb-phone"})
    assert reply.is_success
    assistant = reply.json()["assistant"]
    assert assistant["name"] == "superline"
    assert assistant["greeting"] == "你好，我是 SuperLine。今天感觉怎么样？"
    from superline import profile

    profile.put(PATIENT, "address_as", "何叔", "test")
    renamed = await client.get("/app/v1/bootstrap", headers={"Authorization": "Bearer slb-phone"})
    assert renamed.json()["assistant"]["greeting"] == "何叔，我是 SuperLine。今天感觉怎么样？"
