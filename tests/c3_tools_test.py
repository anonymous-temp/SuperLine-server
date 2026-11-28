"""C3: tool handlers, completion notification, page and orbit data."""
import json
import re
from types import SimpleNamespace

import jsonschema
import pytest

from superline import bus, clock, db
from superline.appapi import confirmations
from superline.config import CONFIG
from superline.integrations import matching as m
from superline.integrations import trials_catalogue as cat
from superline.tools import trials as T
from tests.c3_support import ROOT, FakeCards, FakeInbox, ZHOU, patch_ledger
from tests.test_contracts import validator

SCHEMAS = {n: json.loads((ROOT / f"contracts/schemas/{n}.schema.json").read_text(encoding="utf-8")) for n in ("event", "card", "message")}
BANNED = re.compile("|".join(["(?<!青)" + chr(0x5c9b), chr(0x5c0f) + chr(0x6ee1), chr(0x6f14) + chr(0x793a), "is" + "land", "ming" + "ri"]), re.I)
CTX = SimpleNamespace(patient=ZHOU, request_id="req-c3-0001", reason=None)
NOTICE = cat.NOTICE


@pytest.fixture
def env(monkeypatch, tmp_db, tmp_path):
    monkeypatch.setattr(CONFIG, "home", tmp_path)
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
    assert d["trials"] and all(t["fit"] in ("可能符合", "还说不准") for t in d["trials"])
    assert 0 < len(d["trials"]) < d["matching_total"] and d["next_cursor"] == len(d["trials"])
    assert NOTICE in d["notice"]
    first = d["trials"][0]
    assert first["unknown"] and first["trial_id"] and first["url"].startswith("https://")
    assert all(t["fit_status"] == "unknown" and t["assessment_status"] == "待判定" for t in d["trials"])
    assert res["as_of"].endswith("+08:00")
    card = env.cards.cards[res["card"]]
    assert card["type"] == "push.trial" and card["data"]["trial_id"] == first["trial_id"]
    validator("trial.v2").validate(card["data"])


async def test_prescreen_limit_and_default(env):
    assert len((await T.trial_prescreen(CTX, {"limit": 2}))["data"]["trials"]) == 2
    assert len((await T.trial_prescreen(CTX, {}))["data"]["trials"]) <= 5


async def test_match_start_requires_confirm_token(env):
    consent = await T.trial_match_start(CTX, {"trial_id": "NCT04972669", "request_id": "r-0000001"})
    assert consent["data"]["status"] == "awaiting_confirmation"
    assert env.cards.cards[consent["cards"][0]]["type"] == "confirm.trial"
    with pytest.raises(T.ToolError) as e:
        await T.trial_match_start(CTX, {"trial_id": "NCT99999999", "confirm_token": "cfm_x", "request_id": "r-0000001"})
    assert e.value.code == "not_found"


def token():
    with db.tx() as conn:
        return confirmations.mint(conn, ZHOU, "trial", "NCT04972669")


async def test_match_start_consumes_real_token(env):
    valid = token()
    for offered, ok in (("cfm_bad", False), (valid, True), (valid, False)):
        args = {"trial_id": "NCT04972669", "confirm_token": offered}
        if ok:
            assert (await T.trial_match_start(CTX, args))["data"]["job_id"]
        else:
            with pytest.raises(T.ToolError) as err:
                await T.trial_match_start(CTX, args)
            assert err.value.code == "confirm_invalid"
    await env.ad.service.wait_idle(5)


async def test_full_flow_start_result_notify(env):
    res = await T.trial_match_start(CTX, {"trial_id": "NCT04972669", "confirm_token": token(), "request_id": "r-0000001"})
    d = res["data"]
    assert d["status"] == "queued" and d["eta_min"] == [5, 5] and NOTICE not in res["say"]
    # while running
    mid = await T.trial_match_result(CTX, {})
    assert mid["data"]["runs"][0]["status"] in ("queued", "running") and "大约 5 分钟" in mid["say"]
    await env.ad.service.wait_idle(5)
    done = await T.trial_match_result(CTX, {"trial_id": "NCT04972669"})
    run = done["data"]["runs"][0]
    assert run["status"] == "done" and run["verdict"] == "ineligible" and run["counts"]["not_met"] >= 1
    assert run["notice"] == NOTICE and len(run["criteria"]) == run["counts"]["total"]
    # Blockers first, followed by unknowns and passes.
    verdicts = [c["verdict"] for c in run["criteria"]]
    rank = {"不符合": 0, "碰到排除条件": 0, "还说不准": 1, "符合": 2, "没碰到排除条件": 2}
    assert verdicts == sorted(verdicts, key=rank.get)
    # inbox message + card
    assert len(env.inbox.messages) == 1
    msg = env.inbox.messages[0]
    assert msg["kind"] == "trial" and msg["card"] in env.cards.cards
    jsonschema.validate({"id": 1, "created_at": clock.iso(), "kind": msg["kind"], "speak": msg["speak"], "prompt_hint": msg["prompt_hint"],
                         "card": msg["card"], "priority": msg["priority"]}, SCHEMAS["message"])
    card = env.cards.cards[msg["card"]]
    assert card["type"] == "push.trial" and card["data"]["trial_id"] == "NCT04972669" and NOTICE not in card["data"]["next_step"]
    jsonschema.validate({"card_id": card["card_id"], "type": card["type"], "title": card["title"], "created_at": clock.iso(), "data": card["data"]}, SCHEMAS["card"])
    # event
    ev = [e for e in bus.recent(10) if e["kind"] == "trial.match_result"]
    assert len(ev) == 1 and ev[0]["data"] == {"trial_id": "NCT04972669", "verdict": "ineligible"}
    jsonschema.validate(ev[0], SCHEMAS["event"])


async def test_second_start_for_same_trial_is_not_a_second_run(env):
    args = {"trial_id": "NCT04972669", "confirm_token": token(), "request_id": "r-0000001"}
    a = await T.trial_match_start(CTX, args)
    b = await T.trial_match_start(CTX, dict(args, confirm_token=token(), request_id="r-0000002"))
    assert b["data"]["already"] and b["data"]["job_id"] == a["data"]["job_id"]
    await env.ad.service.wait_idle(5)
    c = await T.trial_match_start(CTX, dict(args, confirm_token=token(), request_id="r-0000003"))
    assert c["data"]["already"] and c["data"]["status"] == "already_current"
    assert len(env.ad.service.store.for_patient(ZHOU)) == 1


async def test_failure_posts_a_plain_message_and_no_card(env):
    class Boom:
        async def execute(self, ctx):
            raise m.MatchFailed("follow_run", "run ended as 'failed'", "run_failed")
    env.ad.service.executor = Boom()
    await T.trial_match_start(CTX, {"trial_id": "NCT04972669", "confirm_token": token(), "request_id": "r-0000001"})
    await env.ad.service.wait_idle(5)
    assert len(env.inbox.messages) == 1 and env.inbox.messages[0]["card"] is None and "没核对完" in env.inbox.messages[0]["speak"]
    assert not [e for e in bus.recent(10) if e["kind"] == "trial.match_result"]
    r = await T.trial_match_result(CTX, {})
    assert r["data"]["runs"][0]["status"] == "failed" and r["say"] == env.inbox.messages[0]["speak"]
    failed = next(t["match"] for t in T.trials_view(ZHOU)["trials"] if t["trial_id"] == "NCT04972669")
    assert failed["label"] == "这次没核对完" and failed["error"]["message"] in r["say"]
    # a failed run may be retried
    env.ad.service.executor = m.FakeExecutor(0.01)
    again = await T.trial_match_start(CTX, {"trial_id": "NCT04972669", "confirm_token": token(), "request_id": "r-0000009"})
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
        await T.trial_match_start(CTX, {"trial_id": "NCT04972669", "confirm_token": token(), "request_id": "r-0000001"})
    assert e.value.code == "unavailable" and e.value.retry


async def test_result_with_no_runs(env):
    r = await T.trial_match_result(CTX, {})
    assert r["data"]["runs"] == [] and "还没一条条核对过" in r["say"]


async def test_big_result_keeps_every_criterion_and_its_evidence(env):
    long = [{"id": f"c{i}", "text": "x" * 300, "kind": "inclusion", "verdict": "met" if i % 2 else "uncertain", "effect": "pass",
             "evidence": "y" * 300, "needs": "z" * 100} for i in range(40)]
    store = env.ad.service.store
    jid = store.create(ZHOU, "NCT04972669", "s")
    store.update(jid, status="done", finished=True, result={"status": "done", "verdict": "uncertain", "criteria": long,
                                                           "counts": {"met": 20, "not_met": 0, "uncertain": 20}, "finished_at": clock.iso()})
    r = await T.trial_match_result(CTX, {"trial_id": "NCT04972669"})
    criteria = r["data"]["runs"][0]["criteria"]
    assert len(criteria) == 40 and size(r) > 3500
    assert all(row["text"] == "x" * 300 and row["reason"] == "y" * 300 for row in criteria)


async def test_views(env):
    v = T.trials_view(ZHOU)
    assert v["trials"] and all("title" in t and t["fit_status"] in ("possible", "unknown", "ineligible") and t["match"] is None for t in v["trials"])
    assert NOTICE in v["notice"]
    o = T.orbit_trials(ZHOU)
    assert o and all(x["category"] == "trial" for x in o) and len(o) <= 8
    await T.trial_match_start(CTX, {"trial_id": "NCT04972669", "confirm_token": token(), "request_id": "r-0000001"})
    status = next(t["match"] for t in T.trials_view(ZHOU)["trials"] if t["trial_id"] == "NCT04972669")
    assert status["label"] == "正在一条条核对"
    await env.ad.service.wait_idle(5)
    v2 = T.trials_view(ZHOU)
    mine = next(t for t in v2["trials"] if t["trial_id"] == "NCT04972669")          # ineligible but matched: shown with its result
    assert mine["match"]["status"] == "done" and mine["match"]["verdict"] == "ineligible"
    assert mine["match"]["label"] == "不符合"
    assert "条里" in mine["match"]["count_text"] and NOTICE in mine["match"]["notice"]
    consent = cat.consent_summary(mine["trial_id"], env.ad.service.store)
    assert consent["title"] == mine["title"] == mine["match"]["title"]
    assert mine["title"][:24] in env.inbox.messages[-1]["speak"]
    assert "病情要点" in consent["what_happens"] and "不带名字" in consent["what_happens"]
    assert next(x for x in T.orbit_trials(ZHOU) if x["trial_id"] == "NCT04972669")["status"] == "match_ineligible"
    assert T.patient_card_trials(ZHOU)["matches"][0]["verdict"] == "ineligible"


async def test_user_visible_strings_follow_the_names_rule(env):
    texts = []
    r = await T.trial_prescreen(CTX, {"limit": 10})
    texts.append(json.dumps(r, ensure_ascii=False))
    texts.append(json.dumps(T.trials_view(ZHOU), ensure_ascii=False))
    await T.trial_match_start(CTX, {"trial_id": "NCT04972669", "confirm_token": token(), "request_id": "r-0000001"})
    await env.ad.service.wait_idle(5)
    texts.append(json.dumps(await T.trial_match_result(CTX, {}), ensure_ascii=False))
    texts.append(json.dumps(env.inbox.messages, ensure_ascii=False))
    texts.append(json.dumps(list(env.cards.cards.values()), ensure_ascii=False))
    for t in texts:
        assert not BANNED.search(t)


def test_tool_names_match_catalogue_and_are_short():
    cat_tools = {t["name"] for t in json.loads((ROOT / "contracts/tools.json").read_text(encoding="utf-8"))["tools"] if t["group"] == "trials"}
    assert set(T.HANDLERS) == cat_tools and all(len(n) <= 22 for n in T.HANDLERS)


async def test_startup_resumes_open_jobs(env):
    store = env.ad.service.store
    jid = store.create(ZHOU, "NCT04972669", "s")
    await T.startup()
    await env.ad.service.wait_idle(5)
    assert (await env.ad.result(jid))["status"] == "done"


async def test_match_eta_defaults_to_five_then_uses_latest_five_successes(env, monkeypatch):
    trial_id = "NCT04972669"
    store = env.ad.service.store
    assert cat.consent_summary(trial_id, store)["duration_min_est"] == 5
    real_time = 1000.0
    monkeypatch.setattr(m, "wall_time", lambda: real_time)

    class TimedExecutor:
        async def execute(self, ctx):
            nonlocal real_time
            real_time += duration
            if duration == 1000:
                raise m.MatchFailed("follow_run", "timed out", "run_timeout")
            return await m.FakeExecutor(0).execute(ctx)

    env.ad.service.executor = TimedExecutor()
    for duration in (1800, 180, 185, 230, 240, 250, 1000):
        await env.ad.start("summary", cat.get(trial_id), patient=ZHOU)
        await env.ad.service.wait_idle(5)

    consent = cat.consent_summary(trial_id, store)
    assert consent["duration_min_est"] == 4
    started = await T.trial_match_start(CTX, {"trial_id": "ChiCTR2100042500",
                                               "confirm_token": confirmations.mint(db.connect(), ZHOU, "trial", "ChiCTR2100042500")})
    assert "大约 4 分钟" in started["say"]
    assert started["data"]["duration_min_est"] == consent["duration_min_est"]
    await env.ad.service.wait_idle(5)


async def test_daily_limit_counts_only_confirmed_starts_per_account(env, monkeypatch, wall_clock):
    monkeypatch.setattr(CONFIG, "trial_daily_limit", 1)
    trial_id = "NCT04972669"
    args = {"trial_id": trial_id, "force": True}
    assert (await T.trial_match_start(CTX, args))["data"]["status"] == "awaiting_confirmation"
    assert (await T.trial_match_start(CTX, {**args, "confirm_token": token()}))["data"]["job_id"]
    held = token()
    with pytest.raises(T.ToolError, match="明天") as exc:
        await T.trial_match_start(CTX, {**args, "confirm_token": held})
    assert exc.value.code == "daily_trial_limit"
    with db.tx() as conn:
        another_token = confirmations.mint(conn, "P888888", "trial", trial_id)
    assert (await T.trial_match_start(SimpleNamespace(patient="P888888"), {
        **args, "confirm_token": another_token,
    }))["data"]["job_id"]
    wall_clock.set("2026-11-19T00:00:00+08:00")
    assert (await T.trial_match_start(CTX, {**args, "confirm_token": held}))["data"]["job_id"]
    await env.ad.service.wait_idle(5)
