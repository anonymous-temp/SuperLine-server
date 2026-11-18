"""C3: tool handlers, completion notification, page and orbit data."""
import json
import re
from types import SimpleNamespace

import jsonschema
import pytest

from superline import bus, clock
from superline.integrations import matching as m
from superline.integrations import trials_catalogue as cat
from superline.tools import trials as T
from tests.c3_support import ROOT, FakeCards, FakeInbox, ZHOU, patch_ledger

SCHEMAS = {n: json.loads((ROOT / f"contracts/schemas/{n}.schema.json").read_text(encoding="utf-8")) for n in ("event", "card", "message")}
BANNED = re.compile("|".join(["(?<!青)" + chr(0x5c9b), chr(0x5c0f) + chr(0x6ee1), chr(0x6f14) + chr(0x793a), "is" + "land", "ming" + "ri"]), re.I)
CTX = SimpleNamespace(patient=ZHOU, request_id="req-c3-0001", reason=None)
NOTICE = "最终能否参加由研究医生判断"


@pytest.fixture
def env(monkeypatch, tmp_db):
    clock.init("2026-11-18T08:00:00+08:00")
    patch_ledger(monkeypatch)
    bus.reset()
    m.DONE_HOOKS.clear()
    T._hooked = False
    ad = m.FakeAdapter(delay_s=0.01, store=m.JobStore(tmp_db))
    inbox, cards = FakeInbox(), FakeCards()
    monkeypatch.setattr(T, "adapter", lambda: ad)
    monkeypatch.setattr(T, "inbox_mod", inbox)
    monkeypatch.setattr(T, "cards_mod", cards)
    T.install_hooks()
    return SimpleNamespace(ad=ad, inbox=inbox, cards=cards)


def size(res) -> int:
    return len(json.dumps(res["data"], ensure_ascii=False))


async def test_prescreen_lists_uncertain_trials_with_unknowns_and_notice(env):
    res = await T.trial_prescreen(CTX, {})
    d = res["data"]
    assert d["trials"] and all(t["fit"] in ("可能符合", "还不确定") for t in d["trials"])
    assert size(res) <= 3500 and NOTICE in res["say"] and NOTICE in d["notice"]
    first = d["trials"][0]
    assert first["unknown"] and first["trial_id"] and first["url"].startswith("https://")
    assert any(t.get("note") for t in d["trials"])                     # title-only trials say so
    assert res["as_of"].endswith("+08:00")
    card = env.cards.cards[res["card"]]
    assert card["type"] == "push.trial" and set(card["data"]) == {"trial_id", "title", "why", "unknown", "next_step"}
    # the model must not see ineligible trials
    ids_ = {t["trial_id"] for t in d["trials"]}
    assert "NCT04972669" not in ids_ and "NCT06165302" not in ids_


async def test_prescreen_limit_and_default(env):
    assert len((await T.trial_prescreen(CTX, {"limit": 2}))["data"]["trials"]) == 2
    assert len((await T.trial_prescreen(CTX, {}))["data"]["trials"]) <= 5


async def test_match_start_requires_confirm_token(env):
    with pytest.raises(T.ToolError) as e:
        await T.trial_match_start(CTX, {"trial_id": "NCT04972669", "request_id": "r-0000001"})
    assert e.value.code == "confirm_required" and "点确认" in str(e.value)
    with pytest.raises(T.ToolError) as e:
        await T.trial_match_start(CTX, {"trial_id": "NCT99999999", "confirm_token": "cfm_x", "request_id": "r-0000001"})
    assert e.value.code == "not_found"


async def test_match_start_uses_s1_confirm_helper_when_present(env, monkeypatch):
    calls = []

    def helper(**kw):
        calls.append(kw)
        if kw["token"] == "cfm_bad":
            raise T.ToolError("confirm_invalid", "请先在 Super-Line 里点确认")
    monkeypatch.setattr(T, "_confirm_helper", lambda: helper)
    with pytest.raises(T.ToolError) as e:
        await T.trial_match_start(CTX, {"trial_id": "NCT04972669", "confirm_token": "cfm_bad", "request_id": "r-0000001"})
    assert e.value.code == "confirm_invalid"
    await T.trial_match_start(CTX, {"trial_id": "NCT04972669", "confirm_token": "cfm_good", "request_id": "r-0000002"})
    assert calls[-1] == {"patient": ZHOU, "kind": "trial", "ref": "NCT04972669", "token": "cfm_good"}
    await env.ad.service.wait_idle(5)


async def test_full_flow_start_result_notify(env):
    res = await T.trial_match_start(CTX, {"trial_id": "NCT04972669", "confirm_token": "cfm_ok", "request_id": "r-0000001"})
    d = res["data"]
    assert d["status"] == "queued" and d["eta_min"] == [15, 40] and NOTICE in res["say"]
    # while running
    mid = await T.trial_match_result(CTX, {})
    assert mid["data"]["runs"][0]["status"] in ("queued", "running") and "15 到 40 分钟" in mid["say"]
    await env.ad.service.wait_idle(5)
    done = await T.trial_match_result(CTX, {"trial_id": "NCT04972669"})
    run = done["data"]["runs"][0]
    assert run["status"] == "done" and run["verdict"] == "ineligible" and run["counts"]["not_met"] >= 1
    assert NOTICE in done["say"] and run["notice"] == NOTICE and size(done) <= 3500
    # not_met listed before met
    verdicts = [c["verdict"] for c in run["criteria"]]
    assert verdicts == sorted(verdicts, key={"不符合": 0, "不确定": 1, "符合": 2}.get)
    # inbox message + card
    assert len(env.inbox.messages) == 1
    msg = env.inbox.messages[0]
    assert msg["kind"] == "trial" and NOTICE in msg["speak"] and msg["card"] in env.cards.cards
    jsonschema.validate({"id": 1, "created_at": clock.iso(), "kind": msg["kind"], "speak": msg["speak"], "prompt_hint": msg["prompt_hint"],
                         "card": msg["card"], "priority": msg["priority"]}, SCHEMAS["message"])
    card = env.cards.cards[msg["card"]]
    assert card["type"] == "push.trial" and card["data"]["trial_id"] == "NCT04972669" and NOTICE in card["data"]["next_step"]
    jsonschema.validate({"card_id": card["card_id"], "type": card["type"], "title": card["title"], "created_at": clock.iso(), "data": card["data"]}, SCHEMAS["card"])
    # event
    ev = [e for e in bus.recent(10) if e["kind"] == "trial.match_result"]
    assert len(ev) == 1 and ev[0]["data"] == {"trial_id": "NCT04972669", "verdict": "ineligible"}
    jsonschema.validate(ev[0], SCHEMAS["event"])


async def test_second_start_for_same_trial_is_not_a_second_run(env):
    args = {"trial_id": "NCT04972669", "confirm_token": "cfm_ok", "request_id": "r-0000001"}
    a = await T.trial_match_start(CTX, args)
    b = await T.trial_match_start(CTX, dict(args, request_id="r-0000002"))
    assert b["data"]["already"] and b["data"]["job_id"] == a["data"]["job_id"]
    await env.ad.service.wait_idle(5)
    c = await T.trial_match_start(CTX, dict(args, request_id="r-0000003"))
    assert c["data"]["already"] and c["data"]["status"] == "done"
    assert len(env.ad.service.store.for_patient(ZHOU)) == 1


async def test_failure_posts_a_plain_message_and_no_card(env):
    class Boom:
        async def execute(self, ctx):
            raise m.MatchFailed("follow_run", "run ended as 'failed'", "run_failed")
    env.ad.service.executor = Boom()
    await T.trial_match_start(CTX, {"trial_id": "NCT04972669", "confirm_token": "cfm_ok", "request_id": "r-0000001"})
    await env.ad.service.wait_idle(5)
    assert len(env.inbox.messages) == 1 and env.inbox.messages[0]["card"] is None and "没能完成" in env.inbox.messages[0]["speak"]
    assert not [e for e in bus.recent(10) if e["kind"] == "trial.match_result"]
    r = await T.trial_match_result(CTX, {})
    assert r["data"]["runs"][0]["status"] == "failed" and "没有完成" in r["say"]
    # a failed run may be retried
    env.ad.service.executor = m.FakeExecutor(0.01)
    again = await T.trial_match_start(CTX, {"trial_id": "NCT04972669", "confirm_token": "cfm_ok", "request_id": "r-0000009"})
    assert not again["data"].get("already")
    await env.ad.service.wait_idle(5)


async def test_start_when_platform_is_unavailable_is_unavailable(env, monkeypatch):
    class Down:
        service = None

        async def start(self, *a, **k):
            from superline.integrations.base import Unavailable
            raise Unavailable("现在取不到平台")
    monkeypatch.setattr(T, "adapter", lambda: Down())
    with pytest.raises(T.ToolError) as e:
        await T.trial_match_start(CTX, {"trial_id": "NCT04972669", "confirm_token": "cfm_ok", "request_id": "r-0000001"})
    assert e.value.code == "unavailable" and e.value.retry


async def test_result_with_no_runs(env):
    r = await T.trial_match_result(CTX, {})
    assert r["data"]["runs"] == [] and "还没有做过" in r["say"]


async def test_big_result_is_compacted_under_the_limit(env):
    long = [{"id": f"c{i}", "text": "x" * 300, "kind": "inclusion", "verdict": "met" if i % 2 else "uncertain", "effect": "pass",
             "evidence": "y" * 300, "needs": "z" * 100} for i in range(40)]
    store = env.ad.service.store
    jid = store.create(ZHOU, "NCT04972669", "s")
    store.update(jid, status="done", finished=True, result={"status": "done", "verdict": "uncertain", "criteria": long,
                                                           "counts": {"met": 20, "not_met": 0, "uncertain": 20}, "finished_at": clock.iso()})
    r = await T.trial_match_result(CTX, {"trial_id": "NCT04972669"})
    assert size(r) <= 3500


async def test_views(env):
    v = T.trials_view(ZHOU)
    assert v["trials"] and all("title" in t and t["fit_status"] in ("eligible", "uncertain") and t["match"] is None for t in v["trials"])
    assert NOTICE in v["notice"]
    o = T.orbit_trials(ZHOU)
    assert o and all(x["category"] == "trial" for x in o) and len(o) <= 8
    await T.trial_match_start(CTX, {"trial_id": "NCT04972669", "confirm_token": "cfm_ok", "request_id": "r-0000001"})
    await env.ad.service.wait_idle(5)
    v2 = T.trials_view(ZHOU)
    mine = next(t for t in v2["trials"] if t["trial_id"] == "NCT04972669")          # ineligible but matched: shown with its result
    assert mine["match"]["status"] == "done" and mine["match"]["verdict"] == "ineligible"
    assert next(x for x in T.orbit_trials(ZHOU) if x["trial_id"] == "NCT04972669")["status"] == "match_ineligible"
    assert T.patient_card_trials(ZHOU)["matches"][0]["verdict"] == "ineligible"


async def test_user_visible_strings_follow_the_names_rule(env):
    texts = []
    r = await T.trial_prescreen(CTX, {"limit": 10})
    texts.append(json.dumps(r, ensure_ascii=False))
    texts.append(json.dumps(T.trials_view(ZHOU), ensure_ascii=False))
    await T.trial_match_start(CTX, {"trial_id": "NCT04972669", "confirm_token": "cfm_ok", "request_id": "r-0000001"})
    await env.ad.service.wait_idle(5)
    texts.append(json.dumps(await T.trial_match_result(CTX, {}), ensure_ascii=False))
    texts.append(json.dumps(env.inbox.messages, ensure_ascii=False))
    texts.append(json.dumps(list(env.cards.cards.values()), ensure_ascii=False))
    for t in texts:
        assert not BANNED.search(t)


def test_tool_names_match_catalogue_and_are_short():
    cat_tools = {t["name"] for t in json.loads((ROOT / "contracts/tools.json").read_text(encoding="utf-8"))["tools"] if t["group"] == "trials"}
    assert set(T.HANDLERS) == cat_tools and all(len(n) <= 22 for n in T.HANDLERS)


def test_register_all_registers_each_handler(monkeypatch):
    got = {}
    monkeypatch.setattr(T, "register", lambda n, f: got.__setitem__(n, f))
    T.register_all()
    assert got == T.HANDLERS


async def test_startup_resumes_open_jobs(env):
    store = env.ad.service.store
    jid = store.create(ZHOU, "NCT04972669", "s")
    await T.startup()
    await env.ad.service.wait_idle(5)
    assert (await env.ad.result(jid))["status"] == "done"
