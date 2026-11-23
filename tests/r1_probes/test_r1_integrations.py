"""R1 review probes: the three platform integrations (C1 memory, C2 frontier, C3 trial matching).

A probe named `test_I<n>_...` demonstrates defect I-<n>: it asserts the correct behaviour and fails while
the defect exists. A probe named `test_ok_...` confirms behaviour that was checked and found correct.
No network: platform adapters run on httpx.MockTransport, everything else on the fakes.
"""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from starlette.testclient import TestClient

from superline import auth, bus, clock, db
from superline.app import create_app
from superline.appapi import confirmations
from superline.config import CONFIG
from superline.integrations import base, frontier
from superline.integrations import matching as m
from superline.integrations import memory as M
from superline.integrations import trials_catalogue as cat
from superline.integrations.base import Unavailable
from superline.tools import memory as TM
from superline.tools import news as TN
from superline.tools import trials as TT
from superline.tools.registry import ToolContext, ToolError
from tests.c2_frontier_test_support import deepseek_transport
from tests.c3_support import FakeCards, FakeInbox, ZHOU, patch_ledger, sample_report
from tests.s1_support import DEVICE, OPERATOR, OTHER, PATIENT, call, client, s1_home  # noqa: F401

KEY = "evk_test_not_a_real_key"
LATIN_WORD = re.compile(r"[A-Za-z]{3,}")
NOTICE = cat.NOTICE
CONTRACT_CODES = {"invalid_argument", "invalid_point", "invalid_value", "future_observation", "already_recorded",
                  "confirm_required", "confirm_invalid", "confirm_expired", "not_found", "unavailable", "rate_limited"}
TRIAL = "NCT07096596"          # prescreen: uncertain for P000043
OTHER_TRIAL = "NCT06355336"


# ------------------------------------------------------------------------------------------- helpers

def raw(status: int, body: bytes):
    return lambda request: httpx.Response(status, content=body, headers={"content-type": "application/json"})


def mem_platform(handler) -> M.PlatformAdapter:
    return M.PlatformAdapter(base="https://platform.invalid", key=KEY, transport=httpx.MockTransport(handler),
                             backoff=(0, 0, 0))


def use_memory(adapter) -> None:
    """Swap the selected memory adapter for the running app (cleared again by the app's shutdown)."""
    base._cache[f"memory:{CONFIG.memory}"] = adapter
    TM._CACHE.clear()


def mctx(patient: str = PATIENT, rid: str = "req-r1-00000001") -> ToolContext:
    return ToolContext(patient=patient, request_id=rid)


def page_token() -> str:
    return auth.mint_page_token(PATIENT)


def all_lines(listing: dict) -> list[dict]:
    return [ln for group in listing["groups"].values() for ln in group]


def settled_memory_page(client):
    deadline = time.monotonic() + 2
    page = client.get(f"/m/api/memory?t={page_token()}")
    while page.json()["syncing"]:
        assert page.status_code == 200
        assert time.monotonic() < deadline, "memory sync did not settle"
        time.sleep(.02)
        page = client.get("/m/api/memory?poll=1")
    assert page.status_code == 200
    return page.json()


def mint_trial(app, ref: str = TRIAL, headers=DEVICE) -> str:
    r = app.post("/app/v1/confirm", headers=headers, json={"kind": "trial", "ref": ref, "decision": "confirm"})
    assert r.status_code == 200, r.text
    return r.json()["confirm_token"]


def wait_run(app, trial_id: str, states=("done", "failed"), timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        res = call(app, "trial_match_result", {"trial_id": trial_id})
        runs = res["data"]["runs"]
        if runs and runs[0]["status"] in states:
            return res
        if time.monotonic() > deadline:
            raise AssertionError(f"match never reached {states}: {runs}")
        time.sleep(0.1)


# ------------------------------------------------------------------------------------------- fixtures

@pytest.fixture
def c2env(tmp_path, monkeypatch):
    """Same set-up as tests/c2_frontier_test.py: seeded ledger, fake frontier, scripted model, card/inbox stand-ins."""
    monkeypatch.setattr(CONFIG, "home", tmp_path)
    clock.init("2026-11-18T10:00:00+08:00", rate=1)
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
    yield SimpleNamespace(cards=cards, posts=posts)
    frontier.set_adapter(None)
    frontier.set_llm_transport(None)
    frontier._busy.clear()


def seed_items():
    items = asyncio.run(frontier.FakeAdapter().recent(None, 100))
    frontier.upsert_items(items)
    return items


@pytest.fixture
def c3env(monkeypatch, tmp_db):
    """Same set-up as tests/c3_tools_test.py."""
    clock.init("2026-11-18T08:00:00+08:00")
    patch_ledger(monkeypatch)
    bus.reset()
    m.DONE_HOOKS.clear()
    TT._hooked = False
    ad = m.FakeAdapter(delay_s=0.01, store=m.JobStore(tmp_db))
    inbox, cards = FakeInbox(), FakeCards()
    monkeypatch.setattr(TT, "adapter", lambda: ad)
    monkeypatch.setattr(TT, "inbox_mod", inbox)
    monkeypatch.setattr(TT, "cards_mod", cards)
    TT.install_hooks()
    yield SimpleNamespace(ad=ad, inbox=inbox, cards=cards)
    m.DONE_HOOKS.clear()
    TT._hooked = False


C3CTX = SimpleNamespace(patient=ZHOU, request_id="req-r1-c3-0001", reason=None)


def c3_token(trial_id: str) -> str:
    with db.tx() as conn:
        return confirmations.mint(conn, ZHOU, "trial", trial_id)


# =========================================================================================== C1 memory

@pytest.mark.parametrize("body", [b"[]", b'"ok"', b"null"])
async def test_I1_memory_platform_malformed_2xx_json_is_unavailable(body):
    """I-1 (C1): a 2xx answer whose JSON is not an object crashes the platform memory adapter with
    AttributeError (memory.py:288 `resp.json().get("data")`) instead of raising Unavailable."""
    ad = mem_platform(raw(200, body))
    turn = [{"role": "user", "text": "我喜欢下午去公园散步", "ts": "2026-11-18T08:00:00+08:00"}]
    bad = []
    for name, fn in [("open_context", lambda: ad.open_context(PATIENT)), ("list", lambda: ad.list(PATIENT)),
                     ("recall", lambda: ad.recall(PATIENT, "散步")), ("overview", lambda: ad.overview(PATIENT)),
                     ("submit_turn", lambda: ad.submit_turn(PATIENT, turn)),
                     ("remember", lambda: ad.remember(PATIENT, "他喜欢散步", "habit", "我喜欢散步"))]:
        try:
            await fn()
        except Unavailable:
            continue
        except Exception as e:  # noqa: BLE001 - the probe reports what escaped
            bad.append(f"{name}: {type(e).__name__}")
        else:
            bad.append(f"{name}: returned as if the answer were fine")
    assert not bad, bad


async def test_I1_memory_records_answer_not_a_list_is_unavailable():
    """I-1 (C1): /records answering an object instead of a list -> AttributeError while iterating its keys
    (memory.py:333) instead of Unavailable."""
    ad = mem_platform(lambda req: httpx.Response(200, json={"data": {"items": [{"id": "nm_1", "value": "x"}]}}))
    with pytest.raises(Unavailable):
        await ad.list(PATIENT)


def test_I1_mem_list_over_mcp_with_malformed_platform_answer_says_unavailable(client):
    """I-1 (C1): through MCP the same platform answer surfaces as error code `internal`
    ("服务暂时无法完成请求"), not `unavailable` ("现在取不到…") as 04-tools/07-integrations require."""
    use_memory(mem_platform(raw(200, b"[]")))
    body = call(client, "mem_list")
    assert not body["ok"]
    assert body["error"]["code"] == "unavailable", body["error"]


def test_I1_operator_person_card_marks_memory_unavailable_on_malformed_answer(client):
    """I-1 consequence: population/api.py:211 catches only Unavailable/MemoryRejected/sqlite3/OSError, so a
    malformed memory answer takes the whole operator person card down instead of marking `memory` unavailable."""
    use_memory(mem_platform(raw(200, b"[]")))
    try:
        r = client.get(f"/api/v1/patients/{PATIENT}", headers=OPERATOR)
    except Exception as e:  # noqa: BLE001 - TestClient re-raises server errors
        pytest.fail(f"person card crashed with {type(e).__name__} instead of marking memory unavailable")
    assert r.status_code == 200 and r.json()["unavailable_fields"] == ["memory"]


@pytest.mark.parametrize("items_body", [b'{"data": null}', b"[]", b'{"data": {"items": [{"title": "no id"}]}}'])
async def test_I1_frontier_platform_malformed_2xx_json_is_unavailable(items_body):
    """I-1 (C2, same class): frontier PlatformAdapter._get/_items/normalize_item (frontier.py:134,141,61) let
    TypeError/AttributeError/KeyError escape on a malformed 2xx answer; news_search then reports `internal`."""
    def handler(req):
        if req.url.path == "/api/auth/login":
            return httpx.Response(200, json={"data": {"csrfToken": "c"}})
        return httpx.Response(200, content=items_body, headers={"content-type": "application/json"})
    ad = frontier.PlatformAdapter(transport=httpx.MockTransport(handler),
                                  account={"base": "https://platform.invalid", "username": "u", "password": "p"})
    bad = []
    for name, fn in (("search", lambda: ad.search("盆底", 3)), ("recent", lambda: ad.recent(None, 10))):
        try:
            await fn()
        except Unavailable:
            continue
        except Exception as e:  # noqa: BLE001
            bad.append(f"{name}: {type(e).__name__}")
        else:
            bad.append(f"{name}: returned as if the answer were fine")
    await ad.aclose()
    assert not bad, bad


@pytest.mark.parametrize("body", [b"[]", b'{"choices": [null]}', b'{"choices": [{"message": null}]}'])
async def test_I1_model_malformed_answer_is_unavailable(body):
    """I-1 (C2, same class): llm_chat (frontier.py:295-297) catches ValueError/KeyError/IndexError only; a
    malformed model answer raises TypeError, so push_cycle/news_search do not treat it as `unavailable`."""
    frontier.set_llm_transport(httpx.MockTransport(raw(200, body)))
    try:
        with pytest.raises(Unavailable):
            await frontier.llm_chat([{"role": "user", "content": "x"}])
    finally:
        frontier.set_llm_transport(None)


FORBIDDEN = httpx.Response(403, json={"error": "scope denied", "code": "memory_scope_denied"})


@pytest.mark.parametrize("name,args", [("mem_open", {}), ("mem_list", {}), ("mem_remember", {"text": "他喜欢散步"})])
async def test_I2_platform_error_answer_is_unavailable(monkeypatch, name, args):
    """I-2 (C1): a platform error answer with a code (403 memory_scope_denied; likewise 400 agent_subject_invalid,
    403 agent_key_project_denied) becomes MemoryRejected. mem_open/mem_list do not catch it at all
    (tools/memory.py:71,145 -> transport `internal`); mem_remember maps it through `_rejected` to
    invalid_argument "这次没有记成，请换个说法再试" (tools/memory.py:53), which tells the model to rephrase."""
    ad = mem_platform(lambda req: FORBIDDEN)
    monkeypatch.setattr(base, "get_memory", lambda: ad)
    try:
        result = await TM.HANDLERS[name](mctx(rid="req-r1-i2-000001"), args)
    except ToolError as e:
        assert e.code == "unavailable", (e.code, e.message)
    except Exception as e:  # noqa: BLE001
        pytest.fail(f"{name}: {type(e).__name__} escaped the handler (transport turns it into `internal`)")
    else:
        assert name == "mem_open" and result["warnings"] == [TM.MIRROR_ERROR]


def test_I2_turns_endpoint_platform_error_answer_is_not_a_500(client):
    """I-2 (C1): POST /app/v1/turns catches only Unavailable (appapi/__init__.py:208). A platform error answer
    on the confirm step (409 memory_learning_paused) raises MemoryRejected -> HTTP 500."""
    def handler(req):
        path = req.url.path.removeprefix("/api/agent-memory/v1")
        if path == "/settings":
            return httpx.Response(200, json={"data": {"learningPaused": False}})
        if path == "/episodes":
            return httpx.Response(202, json={"data": {"candidateId": "cand1", "confirm": {"expectedRevision": 1}}})
        return httpx.Response(409, json={"error": "learning paused", "code": "memory_learning_paused"})
    use_memory(mem_platform(handler))
    try:
        r = client.post("/app/v1/turns", headers=DEVICE, json={
            "request_id": "turn-r1-i2-0001", "turn": [{"role": "user", "text": "我喜欢下午散步", "ts": clock.iso()}]})
    except Exception as e:  # noqa: BLE001
        pytest.fail(f"/app/v1/turns crashed with {type(e).__name__}")
    assert r.status_code < 500, r.text


def test_I3_patient_page_writes_bypass_the_ledger_fact_filter(client):
    """I-3 (C1): /m/api/memory/remember and /m/api/memory/edit (pages/__init__.py:273,295) call the adapter
    directly, without `looks_like_ledger_fact`, so labs and doses typed on 我的记忆 go into memory."""
    fake = M.FakeAdapter()
    use_memory(fake)
    t = page_token()
    assert client.post(f"/m/api/memory/remember?t={t}", json={"text": "PSA 0.02 ng/ml", "category": "about"}).status_code == 404
    asyncio.run(fake.remember(PATIENT, "他喜欢下午散步", "habit", "我喜欢下午散步"))
    line = next(ln["line_id"] for ln in all_lines(asyncio.run(fake.list(PATIENT))) if "散步" in ln["text"])
    edited = client.post(f"/m/api/memory/edit?t={t}", json={"line_id": line, "text": "每天吃一片瑞维鲁胺 80mg", "category": "habit"})
    assert edited.status_code == 400
    stored = [ln["text"] for ln in all_lines(asyncio.run(fake.list(PATIENT)))]
    assert stored == ["他喜欢下午散步"], stored


@pytest.mark.parametrize("text", ["我现在每天吃瑞维鲁胺", "我在用艾瑞恩", "上周打了曲普瑞林", "我每三个月打一次达菲林",
                                  "今天用了三个垫子", "昨晚起夜两次", "今天做了三组提肛"])
def test_I4_ledger_fact_filter_catches_his_drugs_and_checkin_counts(text):
    """I-4 (C1): `_LEDGER_TERMS` (memory.py:97-101) lacks 周叔's own drugs (瑞维鲁胺/艾瑞恩, 曲普瑞林/达菲林, also
    地加瑞克, 阿帕他胺, 达罗他胺, 恩扎卢胺 from trials_catalogue.ADT_DRUGS) and `_UNITS` (memory.py:94) lacks the
    check-in counters 个/块 (pads), 次 (nocturia), 组 (training sets): these facts reach memory."""
    assert M.looks_like_ledger_fact(text)


async def test_I4_his_drug_statement_is_not_sent_to_memory(monkeypatch):
    """I-4 (C1): end to end, mem_remember and submit_turn_for forward "我在吃瑞维鲁胺" / "上周打了曲普瑞林"."""
    fake = M.FakeAdapter()
    monkeypatch.setattr(base, "get_memory", lambda: fake)
    TM._CACHE.clear()
    r = await TM.mem_remember(mctx(rid="req-r1-drug-0001"), {"text": "他在吃瑞维鲁胺", "source_text": "我在吃瑞维鲁胺"})
    s = await TM.submit_turn_for(PATIENT, [{"role": "user", "text": "上周打了曲普瑞林", "ts": "2026-11-18T08:00:00+08:00"}])
    assert r["data"]["status"] == "not_remembered" and s.get("kept", 0) == 0, (r["data"], s)


@pytest.mark.parametrize("text", ["我习惯早上喝温水", "叫我老周就行", "我喜欢下午去公园散步", "下周三我要去复查",
                                  "每天一片瑞维鲁胺", "PSA 0.02", "血压 140/90"])
def test_ok_filter_drops_doses_and_labs_and_keeps_plain_lines(text):
    expected = text in ("每天一片瑞维鲁胺", "PSA 0.02", "血压 140/90")
    assert M.looks_like_ledger_fact(text) is expected


def test_I5_memory_page_errors_are_plain_chinese_with_contract_codes(client):
    """I-5 (C1): pages.memory_error (pages/__init__.py:211-212) returns MemoryRejected's code, message and HTTP
    status as they are: English adapter texts ("that line is not in the forgotten list", "no such memory line
    (it may not be written yet)") and raw platform codes/messages (agent_key_project_denied, memory_conflict,
    http_4xx). web/m/api.js:10 shows `error.message` to the patient."""
    use_memory(M.FakeAdapter())
    t = page_token()
    bad = []
    for path in ("/m/api/memory/restore", "/m/api/memory/forget"):
        err = client.post(f"{path}?t={t}", json={"line_id": "mem:nm_nope"}).json()["error"]
        if LATIN_WORD.search(err["message"]) or err["code"] not in CONTRACT_CODES:
            bad.append((path, err))

    def platform(req):
        path = req.url.path.removeprefix("/api/agent-memory/v1")
        if path == "/forgotten":
            return httpx.Response(200, json={"data": {"items": [{"id": "nm_1", "text": "x", "restore": {"expectedVersion": 2}}]}})
        return httpx.Response(403, json={"error": "key is bound to a project", "code": "agent_key_project_denied"})
    use_memory(mem_platform(platform))
    err = client.post(f"/m/api/memory/restore?t={t}", json={"line_id": "mem:nm_1"}).json()["error"]
    if LATIN_WORD.search(err["message"]) or err["code"] not in CONTRACT_CODES:
        bad.append(("/m/api/memory/restore (platform 403)", err))
    assert not bad, bad


def test_I6_page_forget_reaches_the_operator_view_at_once(client):
    """I-6 (C1): the page forget/restore/remember/edit routes call the adapter directly instead of
    tools.memory.forget_line/restore_line, so the operator memory view keeps serving its 15 s cache
    (tools/memory.py:161-175) as fresh (stamped with the current server_time) and no
    `xiaoyin.memory_forget` event is published."""
    fake = M.FakeAdapter()
    use_memory(fake)
    asyncio.run(fake.remember(PATIENT, "他喜欢下午散步", "habit", "我喜欢下午散步"))
    line = all_lines(asyncio.run(fake.list(PATIENT)))[0]["line_id"]
    before = client.get(f"/api/v1/patients/{PATIENT}/memory", headers=OPERATOR).json()
    assert {ln["line_id"]: ln["status"] for ln in all_lines(before)}[line] == "active"
    events_before = len([e for e in bus.recent(500) if e["kind"] == "xiaoyin.memory_forget"])
    assert client.post(f"/m/api/memory/forget?t={page_token()}", json={"line_id": line}).json()["ok"]
    after = client.get(f"/api/v1/patients/{PATIENT}/memory", headers=OPERATOR).json()
    assert {ln["line_id"]: ln["status"] for ln in all_lines(after)}.get(line) == "forgotten", after["groups"]
    assert len([e for e in bus.recent(500) if e["kind"] == "xiaoyin.memory_forget"]) == events_before + 1


async def test_ok_every_memory_platform_call_carries_x_subject():
    """Checked: every platform memory request carries X-Subject = the patient id (FakePlatform asserts it too)."""
    from tests.c1_platform_test import FakePlatform
    plat = FakePlatform()
    ad = M.PlatformAdapter(base="https://platform.invalid", key=KEY, transport=httpx.MockTransport(plat), backoff=(0, 0, 0))
    s = PATIENT
    await ad.remember(s, "他喜欢下午散步", "habit", "我喜欢下午散步", request_id="req-r1-subj-0001")
    plat.finish(s)
    await ad.open_context(s)
    await ad.recall(s, "散步")
    line = all_lines(await ad.list(s))[0]["line_id"]
    await ad.forget(s, line, None)
    await ad.restore(s, line)
    await ad.forget(s, None, "散步")
    await ad.submit_turn(s, [{"role": "user", "text": "我喜欢去公园", "ts": "2026-11-18T08:00:00+08:00"}])
    await ad.turn_state(s, "cand1", 8)
    await ad.overview(s)
    with pytest.raises(M.MemoryRejected):
        await ad.list("")
    paths = {(r.method, r.url.path.removeprefix("/api/agent-memory/v1")) for r in plat.requests}
    assert {("PUT", "/settings"), ("POST", "/remember"), ("GET", "/context"), ("POST", "/recall"), ("GET", "/records"),
            ("GET", "/forgotten"), ("POST", "/episodes"), ("POST", "/notes/cand1/confirm"), ("GET", "/dashboard")} <= paths
    assert all(r.headers.get("x-subject") == s for r in plat.requests)


def test_ok_memory_subject_comes_from_the_device_token_not_the_model(client):
    """Checked: model-supplied subject/patient arguments are ignored; the adapter gets the token's patient."""
    seen = []

    class Recording(M.FakeAdapter):
        async def list(self, subject):
            seen.append(subject)
            return await super().list(subject)

    use_memory(Recording())
    call(client, "mem_list", {"subject": "P000044", "patient": "P000044"})
    # The second patient's mirror is cold, so mem_open must sync only that subject.
    assert call(client, "mem_open", {"X-Subject": PATIENT}, headers=OTHER)["ok"]
    call(client, "mem_list", headers=OTHER)
    assert seen == [PATIENT, "P000044", "P000044"]


def test_ok_memory_outage_marks_pages_and_operator_views_unavailable(s1_home):
    """Mirror readers degrade during an outage and live operator reads report it."""
    class Down:
        async def _boom(self, *a, **k):
            raise Unavailable("down")
        open_context = list = recall = remember = forget = restore = submit_turn = overview = _boom
    use_memory(Down())
    with TestClient(create_app()) as client:
        for name, args in (("mem_open", {}), ("mem_list", {}), ("mem_recall", {"query": "散步"}),
                           ("mem_remember", {"text": "他喜欢散步", "request_id": "req-r1-down-001"}),
                           ("mem_forget", {"text": "散步", "request_id": "req-r1-down-002"})):
            body = call(client, name, args)
            if name in ("mem_open", "mem_recall"):
                assert body["ok"] and (body["data"]["syncing"] or body["warnings"]), name
            else:
                assert body["error"]["code"] == "unavailable"
                assert "试" in body["error"]["message"], name
        page = settled_memory_page(client)
        assert page["ok"] and page["error"]["message"] == "这页没打开"
        assert not all_lines(page)
        assert client.get(f"/api/v1/patients/{PATIENT}/memory", headers=OPERATOR).status_code == 503
        card = client.get(f"/api/v1/patients/{PATIENT}", headers=OPERATOR).json()
    assert card["memory"] == [] and card["unavailable_fields"] == ["memory"]


def test_I12_foryou_page_api_returns_what_the_page_renders(client, monkeypatch):
    """I-12 (C2/C3 consumers; S1 vs S4 route clash): appapi/pages.py:94-95 registers /m/api/{trajectory,ledger,
    forecast,memory,foryou} and appapi comes before pages in app.PACKAGES (app.py:21), so Starlette serves the
    appapi handlers and pages/__init__.py:353-361 (foryou_data, memory_data, ...) are dead in the assembled app.
    /m/api/foryou answers {"cards": [...]}; web/m/foryou.js reads `news`/`trials`/`notice`/`errors`, so 给你看看
    shows "现在没有小茵推来的新进展" and "按现有资料，现在没有可列出的试验" while pushes and fitting trials exist."""
    monkeypatch.setattr(frontier, "_llm_transport", deepseek_transport())
    frontier.upsert_items(asyncio.run(frontier.FakeAdapter().recent(None, 20)))
    assert asyncio.run(frontier.push_cycle(PATIENT))
    body = client.get(f"/m/api/foryou?t={page_token()}").json()
    assert body.get("news") and body.get("trials") and NOTICE in (body.get("notice") or ""), sorted(body)


def test_I12_memory_page_api_returns_provenance_and_forgotten_lines(s1_home):
    """The synced patient-page payload supplies provenance and a separate forgotten list."""
    fake = M.FakeAdapter()
    use_memory(fake)
    asyncio.run(fake.remember(PATIENT, "他喜欢下午散步", "habit", "我喜欢下午散步"))
    asyncio.run(fake.remember(PATIENT, "他不吃辣", "habit", "我不吃辣"))
    gone = next(ln["line_id"] for ln in all_lines(asyncio.run(fake.list(PATIENT))) if "辣" in ln["text"])
    asyncio.run(fake.forget(PATIENT, gone, None))
    with TestClient(create_app()) as client:
        body = settled_memory_page(client)
    shown_active = [ln["line_id"] for ln in all_lines(body)]
    assert [ln["line_id"] for ln in body.get("forgotten", [])] == [gone] and gone not in shown_active, body
    assert all((ln.get("source") or {}).get("text") for ln in all_lines(body)), body


# =========================================================================================== C2 frontier

def test_I7_not_this_kind_without_a_push_does_not_claim_a_block(c2env):
    """I-7 (C2): news_feedback("not_this_kind") with no pushed item stores a pref with topic NULL, which
    blocked_topics() ignores (frontier.py:583), yet tells the model "记下了，这一类以后不再推。" (news.py:52)."""
    ctx = SimpleNamespace(patient=PATIENT, request_id="fb-r1-0001", reason=None)
    r = asyncio.run(TN.news_feedback(ctx, {"feedback": "not_this_kind", "request_id": "fb-r1-0001"}))
    assert r["data"]["topic"] is None and frontier.blocked_topics(PATIENT) == set()
    assert r["data"]["status"] == "not_recorded"
    assert db.connect().execute("SELECT count(*) FROM frontier_prefs WHERE patient=?", (PATIENT,)).fetchone()[0] == 0
    assert "不再推" not in r["say"], r["say"]


def test_one_per_day_and_quiet_hour_edges(c2env, wall_clock):
    """Verify the daily cap and the wall-clock boundaries at 07:30 and 22:00."""
    seed_items()
    got = []
    for hh in ("08:00", "11:00", "14:00", "17:00", "20:00"):
        wall_clock.set(f"2026-11-18T{hh}:00+08:00")
        got += asyncio.run(frontier.push_cycle(PATIENT))
    assert len(got) == 1
    for when, n in (("2026-11-19T07:29:00", 0), ("2026-11-19T07:30:00", 1), ("2026-11-19T22:00:00", 0),
                    ("2026-11-20T21:59:00", 1), ("2026-11-21T03:00:00", 0)):
        wall_clock.set(when + "+08:00")
        assert len(asyncio.run(frontier.push_cycle(PATIENT))) == n, when


def test_ok_running_match_and_inflight_tool_call_block_pushes(c2env):
    """Checked: a queued/running trial_runs row and an in-flight tool call mark the patient busy."""
    from superline.appapi import activity
    seed_items()
    clock.init("2026-11-18T09:00:00+08:00")
    conn = db.connect()
    conn.execute("INSERT INTO trial_runs(job_id, patient, trial_id, status, started_at) VALUES ('tm_r1probe', ?, ?, 'running', ?)",
                 (PATIENT, TRIAL, clock.iso()))
    activity.refresh(PATIENT)
    assert asyncio.run(frontier.push_cycle(PATIENT)) == []
    conn.execute("UPDATE trial_runs SET status='done' WHERE job_id='tm_r1probe'")
    activity.refresh(PATIENT)
    with activity.tool_call(PATIENT):
        assert asyncio.run(frontier.push_cycle(PATIENT)) == []
    assert len(asyncio.run(frontier.push_cycle(PATIENT))) == 1 and len(c2env.posts) == 1


def test_less_pauses_pushes_for_14_wall_days(c2env, wall_clock):
    seed_items()
    wall_clock.set("2026-11-18T09:00:00+08:00")
    first = asyncio.run(frontier.push_cycle(PATIENT))[0]
    frontier.record_feedback(PATIENT, "less", first["item_id"])
    assert frontier.daily_cap(PATIENT, datetime.fromisoformat("2026-12-02T08:59:00+08:00")) == 0
    assert frontier.daily_cap(PATIENT, datetime.fromisoformat("2026-12-02T09:01:00+08:00")) == 1


def test_ok_model_failures_never_push_made_up_text(c2env):
    """Checked: a rewrite that fails validation, an unclear yes/no and a model outage all push nothing."""
    seed_items()
    clock.init("2026-11-18T09:00:00+08:00")
    frontier.set_llm_transport(deepseek_transport(rewrite_replies=["好的，以下是改写：这项研究很重要。"]))
    assert asyncio.run(frontier.push_cycle(PATIENT)) == []
    unclear = httpx.MockTransport(lambda req: httpx.Response(200, json={"choices": [{"message": {"content": "我觉得可能相关"}}]}))
    frontier.set_llm_transport(unclear)
    assert asyncio.run(frontier.push_cycle(PATIENT)) == []
    frontier.set_llm_transport(httpx.MockTransport(lambda req: httpx.Response(503)))
    assert asyncio.run(frontier.push_cycle(PATIENT)) == []
    with pytest.raises(ToolError) as e:
        asyncio.run(TN.news_search(SimpleNamespace(patient=PATIENT, request_id=None, reason=None), {}))
    assert e.value.code == "unavailable"
    assert c2env.posts == [] and c2env.cards == []


# =========================================================================================== C3 trials

async def test_I8_failed_match_error_text_is_not_passed_through(c3env):
    """I-8 (C3): `_run_summary` (tools/trials.py:75) copies the job's internal error {where, message} into
    trial_match_result (model) and trials_view -> /m/api/foryou `trials[].match` (patient page API):
    English step names and messages such as "check_features" / "this account has no patient-matching (vcr)
    feature on the platform", "HTTP 503 …", or "KeyError: 'id'" from the `internal` branch (matching.py:253)."""
    class Boom:
        async def execute(self, ctx):
            raise m.MatchFailed("check_features", "this account has no patient-matching (vcr) feature on the platform",
                                "vcr_not_enabled")
    c3env.ad.service.executor = Boom()
    await TT.trial_match_start(C3CTX, {"trial_id": TRIAL, "confirm_token": c3_token(TRIAL), "request_id": "r-r1-i8-0001"})
    await c3env.ad.service.wait_idle(5)
    run = (await TT.trial_match_result(C3CTX, {}))["data"]["runs"][0]
    page = next(t for t in TT.trials_view(ZHOU)["trials"] if t["trial_id"] == TRIAL)["match"]
    leaks = {where: " ".join(str(v) for v in (obj.get("error") or {}).values())
             for where, obj in (("trial_match_result", run), ("trials_view", page))}
    assert not [w for w, text in leaks.items() if LATIN_WORD.search(text)], leaks


async def test_I9_match_start_unavailable_message_is_plain(c3env, monkeypatch):
    """I-9 (C3): trial_match_start passes `str(Unavailable)` through as the error message (tools/trials.py:167);
    the contract message is "现在取不到…" and adapter messages are English ("platform answered 503")."""
    class Down:
        service = None

        async def start(self, *a, **k):
            raise Unavailable("platform answered 503")
    monkeypatch.setattr(TT, "adapter", lambda: Down())
    with pytest.raises(ToolError) as e:
        await TT.trial_match_start(C3CTX, {"trial_id": TRIAL, "confirm_token": c3_token(TRIAL), "request_id": "r-r1-i9-0001"})
    assert e.value.code == "unavailable"
    assert e.value.message == "试验核对暂时用不了，等会儿再试。"


def test_I10_every_uncertain_criterion_says_what_would_settle_it():
    """I-10 (C3, minor): when the platform's uncertain criterion carries no `missingFact`, map_report leaves
    `needs` None (matching.py:323) and `_run_summary` drops it (tools/trials.py:89), although the catalogue
    has the settling test for that criterion (check `needs_zh` / ATTR_NEEDS)."""
    rep = sample_report("NCT04972669", "uncertain")
    for crit in rep["rows"][0]["criteria"]:
        if crit["verdict"] == "unknown":
            crit.pop("missingFact", None)
    res = m.map_report(rep, "NCT04972669", cat.get("NCT04972669"))
    job = {"job_id": "tm_r1", "patient": ZHOU, "trial_id": "NCT04972669", "status": "done", "started_at": clock.iso(),
           "result": {**res, "finished_at": clock.iso()}}
    uncertain = [c for c in TT._run_summary(job)["criteria"] if c["verdict"] == "还说不准"]
    assert uncertain and all(c.get("needs") for c in uncertain), uncertain
    assert any("临床 T 分期" in criterion["needs"] for criterion in uncertain)


@pytest.mark.parametrize("elig,verdict", [("eligible", "eligible"), ("ineligible", "ineligible"),
                                          ("uncertain", "uncertain"), ("not-assessed", "uncertain")])
def test_ok_three_verdicts_with_one_notice_on_completion(c3env, elig, verdict):
    res = m.map_report(sample_report("NCT04972669", elig), "NCT04972669", cat.get("NCT04972669"))
    assert res["verdict"] == verdict
    job = {"job_id": "tm_r1", "patient": ZHOU, "trial_id": "NCT04972669", "status": "done", "started_at": clock.iso(),
           "facts_version": m.review_facts_version(ZHOU),
           "criteria_version": m.review_criteria_version(cat.get("NCT04972669"), TT.v2.catalogue().get("NCT04972669")),
           "result": {**res, "finished_at": clock.iso()}}
    TT.notify_done(job)
    msg = c3env.inbox.messages[-1]
    assert msg["speak"].count(NOTICE) == 1
    assert NOTICE not in c3env.cards.cards[msg["card"]]["data"]["next_step"]
    summary = TT._run_summary(job)
    assert summary["notice"] == NOTICE and summary["verdict"] == verdict
    assert all(c.get("needs") for c in summary["criteria"] if c["verdict"] == "还说不准")


def test_ok_match_start_confirm_gate_over_mcp(client, monkeypatch):
    """Missing tokens produce a consent card. Only a fresh, scoped token starts the check."""
    def start(token, req):
        args = {"trial_id": TRIAL, "request_id": req}
        if token is not None:
            args["confirm_token"] = token
        body = call(client, "trial_match_start", args)
        assert "cfm_" not in json.dumps(body, ensure_ascii=False)
        return body
    awaiting = start(None, "r1-gate-0001")
    assert awaiting["ok"] and awaiting["data"]["status"] == "awaiting_confirmation" and awaiting["cards"]
    assert start(mint_trial(client, OTHER_TRIAL), "r1-gate-0002")["error"]["code"] == "confirm_invalid"
    assert start(mint_trial(client, headers=OTHER), "r1-gate-0003")["error"]["code"] == "confirm_invalid"
    assert start("cfm_" + "A" * 32, "r1-gate-0004")["error"]["code"] == "confirm_invalid"
    stale = mint_trial(client)
    monkeypatch.setattr(confirmations, "wall_now", lambda: time.time() + 601)
    expired = start(stale, "r1-gate-0005")
    monkeypatch.setattr(confirmations, "wall_now", time.time)
    assert expired["error"]["code"] == "confirm_expired" and expired["say"] == confirmations.PROMPT
    fresh = mint_trial(client)
    ok = start(fresh, "r1-gate-0006")
    assert ok["ok"] and ok["data"]["job_id"].startswith("tm_")
    assert start(fresh, "r1-gate-0007")["error"]["code"] == "confirm_invalid"
    wait_run(client, TRIAL)


def test_ok_no_confirm_token_string_anywhere(client):
    """Checked: after a full match flow no `cfm_` string is in tool results, inbox, cards, pages, operator APIs,
    events, any database table (confirm_tokens holds hashes only) or the audit log."""
    token = mint_trial(client)
    texts = {"start": json.dumps(call(client, "trial_match_start", {
        "trial_id": TRIAL, "request_id": "r1-sweep-0001", "confirm_token": token, "reason": f"他同意了 {token}"}), ensure_ascii=False)}
    texts["result"] = json.dumps(wait_run(client, TRIAL), ensure_ascii=False)
    texts["prescreen"] = json.dumps(call(client, "trial_prescreen"), ensure_ascii=False)
    inbox = client.get("/app/v1/inbox?wait=0", headers=DEVICE)
    texts["inbox"] = inbox.text
    for row in db.connect().execute("SELECT id FROM cards"):
        texts[row[0]] = client.get(f"/app/v1/cards/{row[0]}", headers=DEVICE).text
    texts["foryou"] = client.get(f"/m/api/foryou?t={page_token()}").text
    for suffix in ("", "/orbit"):
        texts["operator" + suffix] = client.get(f"/api/v1/patients/{PATIENT}{suffix}", headers=OPERATOR).text
    texts["events"] = json.dumps(bus.recent(1000), ensure_ascii=False)
    raw_db = sqlite3.connect(CONFIG.db_path)
    for (table,) in raw_db.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        if table != "confirm_tokens":
            texts["db:" + table] = repr(raw_db.execute(f"SELECT * FROM {table}").fetchall())
    raw_db.close()
    log = CONFIG.home / "logs" / "superline.log"
    texts["audit"] = log.read_text(encoding="utf-8") if log.exists() else ""
    assert any("trial" in t for t in [inbox.text])
    assert not [k for k, v in texts.items() if "cfm_" in v]


# =========================================================================================== restart

def test_ok_restart_keeps_pushes_prefs_and_runs_and_finishes_the_running_match(s1_home, monkeypatch):
    """Checked: frontier_pushes / frontier_prefs / trial_runs survive a restart on the same home, and a match that
    was running resumes (same job, no second run) and finishes with its inbox message."""
    monkeypatch.setenv("SUPERLINE_FAKE_MATCH_DELAY", "30")
    monkeypatch.setattr(frontier, "_llm_transport", deepseek_transport())
    with TestClient(create_app()) as first:
        frontier.upsert_items(asyncio.run(frontier.FakeAdapter().recent(None, 20)))
        asyncio.run(frontier.push_cycle(PATIENT))
        pushes = frontier.pushes_on(PATIENT, clock.real.today())
        assert pushes
        frontier.record_feedback(PATIENT, "less", pushes[0]["item_id"])
        job = call(first, "trial_match_start", {"trial_id": TRIAL, "request_id": "r1-restart-0001",
                                                 "confirm_token": mint_trial(first)})["data"]["job_id"]
        wait_run(first, TRIAL, states=("running",))
    monkeypatch.setenv("SUPERLINE_FAKE_MATCH_DELAY", "0.05")
    with TestClient(create_app()) as second:
        assert [p["item_id"] for p in frontier.pushes_on(PATIENT, clock.real.today())] == [p["item_id"] for p in pushes]
        assert frontier.daily_cap(PATIENT) == 0
        done = wait_run(second, TRIAL)
        runs = done["data"]["runs"]
        assert len(runs) == 1 and runs[0]["job_id"] == job and runs[0]["status"] == "done"
        assert NOTICE in done["say"]
        assert any(msg.get("kind") == "trial" for msg in second.get("/app/v1/inbox?wait=0", headers=DEVICE).json()["messages"])


def test_I11_remembered_lines_survive_a_restart(s1_home):
    """I-11 (C1, contract): `memory_cache` (db_schema.sql:56, "memory_cache = C1") is never written or read;
    tools/memory.py keeps an in-process dict instead, and the fake adapter's lines live in the process. In fake
    mode (SUPERLINE_MEMORY default) everything remembered is gone after a restart and 我的记忆 says
    "目前还没有记下什么" as if nothing had been said."""
    with TestClient(create_app()) as first:
        assert call(first, "mem_remember", {"text": "他喜欢下午散步", "request_id": "r1-mem-restart-1"})["ok"]
        assert call(first, "mem_list")["data"]["total"] == 1
        created = call(first, "mem_remember", {"text": "他不吃辣", "request_id": "r1-mem-restart-2"})
        forgotten = call(first, "mem_forget", {"line_id": created["data"]["line_id"], "request_id": "r1-mem-restart-3"})
        line_id = forgotten["data"]["line_id"]
    with TestClient(create_app()) as second:
        assert call(second, "mem_list")["data"]["total"] == 1
        response = second.get(f"/m/api/memory?t={page_token()}").json()
        assert [line["line_id"] for line in response["forgotten"]] == [line_id]
        assert second.post("/m/api/memory/restore", json={"line_id": line_id}).json()["ok"]
        assert call(second, "mem_list")["data"]["total"] == 2
