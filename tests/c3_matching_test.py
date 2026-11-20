"""C3: the platform conversation against a fake platform (httpx.MockTransport), the job queue, resume, fake adapter."""
import asyncio
import json

import pytest

from superline import clock, db
from superline.integrations import matching as m
from superline.integrations import trials_catalogue as cat
from superline.integrations.base import Unavailable
from tests.c3_support import FakePlatform, ZHOU, patch_ledger, sample_report

CREDS = {"base": "https://platform.test", "username": "svc", "password": "pw-not-real"}
TRIAL = "NCT04972669"


async def no_sleep(_s):
    await asyncio.sleep(0)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    clock.init("2026-11-18T08:00:00+08:00")
    patch_ledger(monkeypatch)
    monkeypatch.setattr(m, "DONE_HOOKS", [])


def make(platform: FakePlatform, tmp_db, **kw):
    client = m.PlatformClient(CREDS, transport=platform.transport())
    store = m.JobStore(tmp_db)
    ex = dict(sleep=no_sleep, poll_s=0, plugin_timeout_s=50, grace_polls=2, session_retry_s=0, plugin_step_s=1)
    ex.update(kw)
    ad = m.PlatformAdapter(client=client, store=store, **ex)
    return ad, store


async def run_one(ad, trial=TRIAL):
    r = await ad.start(cat.patient_summary(ZHOU), cat.get(trial), patient=ZHOU)
    await ad.service.wait_idle(10)
    return r["job_id"], await ad.result(r["job_id"])


async def test_happy_path_maps_three_kinds_and_follows_the_contract(tmp_db):
    p = FakePlatform()
    ad, store = make(p, tmp_db)
    jid, res = await run_one(ad)
    assert res["status"] == "done" and res["verdict"] == "uncertain"
    assert res["counts"] == {"met": 2, "not_met": 2, "uncertain": 1, "not_applicable": 1, "total": 5,
                             "pass": 2, "blocks": 2, "unknown": 1}
    kinds = {c["verdict"] for c in res["criteria"]}
    assert kinds == {"met", "not_met", "uncertain"}
    # exclusion that is met blocks; exclusion not met passes
    by = {c["id"]: c for c in res["criteria"]}
    assert by["criterion:5"]["verdict"] == "met" and by["criterion:5"]["effect"] == "blocks"
    assert by["criterion:4"]["verdict"] == "not_met" and by["criterion:4"]["effect"] == "pass"
    assert by["criterion:2"]["effect"] == "blocks" and by["criterion:3"]["needs"] == "临床 T 分期" and by["criterion:3"]["effect"] == "unknown"
    assert res["open_questions"] == ["临床 T 分期"]
    # order of platform calls
    seq = [c for c in p.calls if c[1] != "/api/agent-runs"]
    paths = [f"{a} {b}" for a, b in seq]
    want = ["POST /api/auth/login", "GET /api/me", "GET /api/projects", "POST /api/projects", "POST /api/runtime/sessions",
            "PUT /api/research-sessions/sess_1", "GET /api/patient-matching", "POST /api/agent-runs/dispatch"]
    assert paths[:len(want)] == want
    assert paths[-4:] == ["GET /api/runtime/sessions/sess_1/transcript", f"GET {p.ARTIFACT}",
                          "POST /api/commands/stop_runtime", "DELETE /api/projects/proj_1"]
    assert p.project_events == [("create", "proj_1"), ("stop", "proj_1"), ("delete", "proj_1")]
    assert p.errors == []
    # the dispatched text: summary, trial id, instruction; no name
    d = next(iter(p.dispatches.values()))
    assert TRIAL in d["text"] and "不要提问" in d["text"] and "match_report" in d["text"] and "68 岁" in d["text"]
    for bad in ("周叔", "周建国"):
        assert bad not in d["text"]
    # persisted ids
    j = store.get(jid)
    assert j["project_id"] == "proj_1" and j["session_id"] == "sess_1" and j["run_id"] == "run_1" and j["status"] == "done"
    assert j["result"]["report_artifact"] == p.ARTIFACT


async def test_project_is_reused_across_jobs_with_switch_off(tmp_db, monkeypatch):
    monkeypatch.setenv("SUPERLINE_MATCH_PROJECT_PER_JOB", "0")
    p = FakePlatform()
    ad, _ = make(p, tmp_db)
    await run_one(ad)
    p.dispatches.clear()
    await run_one(ad, "NCT06511141")
    assert [c for c in p.calls if c == ("POST", "/api/projects")] == [("POST", "/api/projects")]
    assert p.logins == 1
    assert p.projects[0]["name"] == m.PROJECT_NAME and p.runtime_stops == 0


@pytest.mark.parametrize("isolated", [True, False])
async def test_cross_study_model_denial(tmp_db, monkeypatch, isolated):
    monkeypatch.setenv("SUPERLINE_MATCH_PROJECT_PER_JOB", "1" if isolated else "0")
    p = FakePlatform(reject_multiple_studies=True)
    ad, store = make(p, tmp_db)
    first_jid, first = await run_one(ad)
    p.report = sample_report("NCT06511141")
    second_jid, second = await run_one(ad, "NCT06511141")
    assert first["status"] == "done"
    if isolated:
        assert second["status"] == "done" and p.model_denials == []
        assert store.get(first_jid)["project_id"] != store.get(second_jid)["project_id"]
        assert p.project_events == [(action, f"proj_{i}") for i in (1, 2) for action in ("create", "stop", "delete")]
        assert p.projects == []
    else:
        assert second["status"] == "failed" and second["error"]["code"] == "runtime_session_error"
        assert p.model_denials == [(403, "vcr_cloud_processing_not_authorized")] * 2
    assert p.max_active == 1


async def test_legacy_runtime_is_stopped_before_allocating_an_isolated_project(tmp_db, monkeypatch):
    monkeypatch.setenv("SUPERLINE_MATCH_PROJECT_PER_JOB", "0")
    p = FakePlatform()
    old, _ = make(p, tmp_db)
    _, first = await run_one(old)
    assert first["status"] == "done" and p.runtimes == {"proj_1"}
    monkeypatch.delenv("SUPERLINE_MATCH_PROJECT_PER_JOB")
    new, _ = make(p, tmp_db)
    _, second = await run_one(new)
    assert second["status"] == "done" and p.max_active == 1
    assert p.project_events.index(("stop", "proj_1")) < p.project_events.index(("create", "proj_2"))
    assert [project["name"] for project in p.projects] == [m.PROJECT_NAME]


async def test_resume_retries_delete_without_reopening_finished_job(tmp_db, caplog):
    p = FakePlatform(delete_failures=1)
    original, _ = make(p, tmp_db)
    jid, result = await run_one(original)
    assert result["status"] == "done"
    assert p.runtimes == set() and len(p.projects) == 1
    assert "delete_project" in caplog.text
    await original.aclose()
    restarted, _ = make(p, tmp_db)
    assert await restarted.resume() == 0
    await restarted.service.wait_idle(5)
    assert await restarted.result(jid) == result and p.projects == []
    assert p.project_events == [("create", "proj_1"), ("stop", "proj_1"), ("delete", "proj_1"), ("delete", "proj_1")]


async def test_project_limit_cleans_own_leftovers_and_retries_once(tmp_db):
    p = FakePlatform(delete_failures=2, project_limit=1)
    ad, _ = make(p, tmp_db)
    _, first = await run_one(ad)
    _, second = await run_one(ad)
    assert first["status"] == second["status"] == "done"
    assert p.project_events.count(("limit", "")) == 1
    assert p.project_events[-5:] == [("limit", ""), ("delete", "proj_1"), ("create", "proj_2"),
                                    ("stop", "proj_2"), ("delete", "proj_2")]


async def test_project_limit_still_full_reports_clear_error(tmp_db):
    p = FakePlatform(project_limit=1)
    p.projects.append({"id": "other", "name": "unrelated"})
    ad, _ = make(p, tmp_db)
    _, res = await run_one(ad)
    assert res["status"] == "failed"
    assert res["error"]["where"] == "create_project" and res["error"]["code"] == "project_limit_exceeded"
    assert p.project_events == [("limit", ""), ("limit", "")]
    assert p.projects == [{"id": "other", "name": "unrelated"}]


async def test_unconfirmed_stop_prevents_a_second_runtime(tmp_db):
    p = FakePlatform(stop_failures=100)
    ad, _ = make(p, tmp_db)
    _, first = await run_one(ad)
    _, second = await run_one(ad)
    assert first["status"] == "done" and p.runtimes == {"proj_1"}
    assert second["status"] == "failed" and second["error"]["code"] == "runtime_cleanup_pending"
    assert p.sessions == p.max_active == 1 and ("delete", "proj_1") not in p.project_events
    p.stop_failures = 0
    restarted, _ = make(p, tmp_db)
    await restarted.resume()
    await restarted.service.wait_idle(5)
    assert p.runtimes == set() and p.projects == []


async def test_cancelled_platform_run_releases_its_project(tmp_db):
    p = FakePlatform(cancel_run=True)
    ad, _ = make(p, tmp_db)
    _, res = await run_one(ad)
    assert res["status"] == "failed" and res["error"]["code"] == "run_cancelled"
    assert p.project_events == [("create", "proj_1"), ("stop", "proj_1"), ("delete", "proj_1")]


async def test_continuation_rounds_are_followed(tmp_db):
    p = FakePlatform(run_polls=1, continuation_polls=2)
    ad, store = make(p, tmp_db)
    jid, res = await run_one(ad)
    assert res["status"] == "done" and res["rounds"] == 2
    assert any(k.startswith("pm_") for k in p.dispatches)
    # it did not read the report before the continuation run had finished
    runs_polls_before_read = [i for i, c in enumerate(p.calls) if c[1] == "/api/agent-runs"]
    transcript_at = next(i for i, c in enumerate(p.calls) if c[1].endswith("/transcript"))
    assert runs_polls_before_read[-1] < transcript_at and len(runs_polls_before_read) >= 5


async def test_run_failure_ends_job_with_precise_step(tmp_db):
    p = FakePlatform(fail_run=True)
    ad, store = make(p, tmp_db)
    jid, res = await run_one(ad)
    assert res["status"] == "failed" and res["error"]["where"] == "follow_run" and res["error"]["code"] == "run_failed"
    assert store.get(jid)["status"] == "failed" and store.get(jid)["finished_at"]
    assert p.project_events[-2:] == [("stop", "proj_1"), ("delete", "proj_1")]


async def test_missing_report_artifact_is_a_failure_not_an_invention(tmp_db):
    p = FakePlatform(transcript_has_report=False)
    ad, _ = make(p, tmp_db)
    _, res = await run_one(ad)
    assert res["status"] == "failed" and res["error"]["where"] == "find_report"


async def test_vcr_feature_missing(tmp_db):
    ad, _ = make(FakePlatform(vcr=False), tmp_db)
    _, res = await run_one(ad)
    assert res["status"] == "failed" and res["error"]["code"] == "vcr_not_enabled"


async def test_missing_credentials_is_unavailable(tmp_db):
    ad = m.PlatformAdapter(client=m.PlatformClient({}), store=m.JobStore(tmp_db))
    _, res = await run_one(ad)
    assert res["status"] == "failed" and res["error"]["code"] == "unavailable" and res["error"]["where"] == "platform"


async def test_platform_unreachable_is_unavailable(tmp_db):
    import httpx

    def boom(req):
        raise httpx.ConnectError("down")
    client = m.PlatformClient(CREDS, transport=httpx.MockTransport(boom))
    ad = m.PlatformAdapter(client=client, store=m.JobStore(tmp_db), sleep=no_sleep, poll_s=0)
    _, res = await run_one(ad)
    assert res["status"] == "failed" and res["error"]["code"] == "unavailable"


async def test_runtime_slot_busy_is_retried(tmp_db):
    p = FakePlatform(session_429=3)
    ad, _ = make(p, tmp_db)
    _, res = await run_one(ad)
    assert res["status"] == "done" and sum(1 for c in p.calls if c == ("POST", "/api/runtime/sessions")) == 4


async def test_plugin_waiting_triggers_warmup_then_effective(tmp_db):
    p = FakePlatform(plugin_states=["waiting"] * 70 + ["effective"])
    ad, store = make(p, tmp_db, plugin_timeout_s=400)
    jid, res = await run_one(ad)
    assert res["status"] == "done"
    assert any(k.endswith("-warm") for k in p.dispatches)
    assert store.get(jid)["progress"]["warmup"] is True


async def test_plugin_uninstalled_gets_installed(tmp_db):
    p = FakePlatform(plugin_states=["uninstalled", "waiting", "effective"])
    ad, _ = make(p, tmp_db)
    _, res = await run_one(ad)
    assert res["status"] == "done" and ("POST", "/api/patient-matching") in p.calls


async def test_plugin_never_effective_fails_with_state(tmp_db, caplog):
    p = FakePlatform(plugin_states=["failed"])
    ad, _ = make(p, tmp_db, plugin_timeout_s=30)
    _, res = await run_one(ad)
    assert res["status"] == "failed" and res["error"]["code"] == "plugin_not_effective"
    assert "patient-matching plugin still 'failed'" in caplog.text


async def test_expired_session_relogs_in(tmp_db):
    p = FakePlatform(expire_session_once=True)
    ad, _ = make(p, tmp_db)
    _, res = await run_one(ad)
    assert res["status"] == "done" and p.logins == 2


async def test_queue_runs_one_at_a_time_in_order(tmp_db):
    p = FakePlatform(run_polls=3)
    ad, store = make(p, tmp_db)
    order = []
    orig = ad.executor.execute

    async def tracked(ctx):
        order.append(("start", ctx.job_id))
        p.report = sample_report(ctx.job["trial_id"])
        r = await orig(ctx)
        order.append(("end", ctx.job_id))
        return r
    ad.executor.execute = tracked
    a = await ad.start("s", cat.get(TRIAL), patient=ZHOU)
    b = await ad.start("s", cat.get("NCT06511141"), patient=ZHOU)
    assert a["status"] == "queued" and b["queue_position"] == 1
    await ad.service.wait_idle(10)
    assert order == [("start", a["job_id"]), ("end", a["job_id"]), ("start", b["job_id"]), ("end", b["job_id"])]
    assert (await ad.result(a["job_id"]))["status"] == "done" and (await ad.result(b["job_id"]))["status"] == "done"


async def test_restart_resumes_without_a_second_dispatch(tmp_db):
    p = FakePlatform(freeze=True)                       # the run never finishes in the first process
    ad1, store = make(p, tmp_db)
    r = await ad1.start(cat.patient_summary(ZHOU), cat.get(TRIAL), patient=ZHOU)
    for _ in range(200):
        j = store.get(r["job_id"])
        if j["phase"] == "following":
            break
        await asyncio.sleep(0.01)
    assert j["status"] == "running" and j["run_id"] == "run_1" and j["session_id"] == "sess_1"
    await ad1.service.shutdown()                        # the process dies
    assert store.get(r["job_id"])["status"] == "running"
    p.finish()                                          # the platform finished meanwhile
    ad2, _ = make(p, tmp_db)                            # new process: new client, same database
    n = await ad2.resume()
    assert n == 1
    await ad2.service.wait_idle(10)
    res = await ad2.result(r["job_id"])
    assert res["status"] == "done" and res["verdict"] == "uncertain"
    assert len(p.dispatches) == 1 and p.sessions == 1                     # nothing was created twice
    assert [c for c in p.calls if c == ("POST", "/api/projects")] == [("POST", "/api/projects")]


async def test_resume_with_queued_job_that_never_started(tmp_db):
    p = FakePlatform()
    store = m.JobStore(tmp_db)
    jid = store.create(ZHOU, TRIAL, "summary")
    ad, _ = make(p, tmp_db)
    assert await ad.resume() == 1
    await ad.service.wait_idle(10)
    assert (await ad.result(jid))["status"] == "done"


async def test_done_hook_fires_for_done_and_failed(tmp_db):
    seen = []
    m.DONE_HOOKS.append(lambda job: seen.append((job["status"], job["trial_id"])))
    ad, _ = make(FakePlatform(), tmp_db)
    await run_one(ad)
    ad2, _ = make(FakePlatform(fail_run=True), tmp_db)
    await run_one(ad2)
    assert seen == [("done", TRIAL), ("failed", TRIAL)]


async def test_a_crashing_hook_does_not_break_the_job(tmp_db):
    def bad(job):
        raise RuntimeError("x")
    m.DONE_HOOKS.append(bad)
    ad, _ = make(FakePlatform(), tmp_db)
    _, res = await run_one(ad)
    assert res["status"] == "done"


async def test_run_asking_a_question_is_answered(tmp_db):
    p = FakePlatform(run_polls=3)
    orig = p.handle
    state = {"answered": 0}

    def handle(req):
        if req.url.path == "/api/agent-runs":
            r = orig(req)
            data = json.loads(r.content)["data"]
            for run in data:
                if run["status"] == "running" and not run["dispatchId"].endswith("-warm"):
                    run["status"] = "waiting_for_question"
            return __import__("httpx").Response(200, json={"data": data})
        if req.url.path.endswith("/events"):
            return __import__("httpx").Response(200, text='{"id":"evt_9","type":"question/requested"}')
        if "/interactions/" in req.url.path:
            state["answered"] += 1
            assert json.loads(req.content)["decision"] == "answer"
            return __import__("httpx").Response(200, json={"data": {}})
        return orig(req)
    p.handle = handle
    ad, _ = make(p, tmp_db)
    _, res = await run_one(ad)
    assert res["status"] == "done" and state["answered"] == 1


# ---- mapping

def test_map_report_eligible_and_not_assessed():
    rep = sample_report(eligibility="eligible")
    assert m.map_report(rep, TRIAL)["verdict"] == "eligible"
    rep["rows"][0]["clinicalEligibility"] = "not-assessed"
    assert m.map_report(rep, TRIAL)["verdict"] == "uncertain"
    with pytest.raises(m.MatchFailed):
        m.map_report({"rows": []}, TRIAL)


def test_map_report_falls_back_to_catalogue_text_when_report_has_no_text():
    rep = sample_report()
    for c in rep["rows"][0]["criteria"]:
        c.pop("text")
    rep["rows"][0]["criteria"][0]["criterionId"] = "ecog"
    out = m.map_report(rep, TRIAL, cat.get(TRIAL))
    assert out["criteria"][0]["text"] == "ECOG score:0-1"
    assert out["criteria"][1]["text"] == "第 2 条入选标准"


# ---- fake adapter

async def test_fake_adapter_returns_realistic_result_after_delay(tmp_db):
    ad = m.FakeAdapter(delay_s=0.05, store=m.JobStore(tmp_db))
    r = await ad.start(cat.patient_summary(ZHOU), cat.get(TRIAL), patient=ZHOU)
    assert r["status"] == "queued"
    assert (await ad.result(r["job_id"]))["status"] in ("queued", "running")
    await ad.service.wait_idle(5)
    res = await ad.result(r["job_id"])
    assert res["status"] == "done" and res["verdict"] == "ineligible"
    assert {"met", "not_met", "uncertain"} == {c["verdict"] for c in res["criteria"]}
    assert any(c["verdict"] == "not_met" and "4-6" in c["text"] for c in res["criteria"])
    assert all(c["needs"] for c in res["criteria"] if c["verdict"] == "uncertain")


async def test_result_for_unknown_job(tmp_db):
    ad = m.FakeAdapter(store=m.JobStore(tmp_db))
    with pytest.raises(KeyError):
        await ad.result("tm_nope")


def test_selector_returns_fake_by_default():
    from superline.integrations import base
    assert isinstance(base.get_matching(), m.FakeAdapter)


# ---- tolerance for platform field names (unverified shapes: never hang, never invent)

def _wrap(p, fn):
    orig = p.handle
    p.handle = lambda req: fn(req, orig)
    return p


async def test_run_with_end_timestamp_and_odd_status_counts_as_finished(tmp_db):
    import httpx

    def fn(req, orig):
        r = orig(req)
        if req.url.path == "/api/agent-runs":
            data = json.loads(r.content)["data"]
            for run in data:
                if run["status"] == "completed":
                    run["status"], run["endedAt"] = "settled", "2026-11-18T09:00:00Z"
            return httpx.Response(200, json={"data": data})
        return r
    p = _wrap(FakePlatform(), fn)
    ad, _ = make(p, tmp_db)
    _, res = await run_one(ad)
    assert res["status"] == "done"


async def test_run_missing_from_list_is_looked_up_directly(tmp_db):
    import httpx

    def fn(req, orig):
        if req.url.path == "/api/agent-runs":
            return httpx.Response(200, json={"data": []})
        if req.url.path.startswith("/api/runs/run_1") and not req.url.path.endswith("/events"):
            return httpx.Response(200, json={"data": {"id": "run_1", "status": "completed"}})
        return orig(req)
    p = _wrap(FakePlatform(), fn)
    ad, _ = make(p, tmp_db)
    _, res = await run_one(ad)
    assert res["status"] == "done"


async def test_malformed_run_returns_unavailable(tmp_db):
    import httpx

    def fn(req, orig):
        if req.url.path == "/api/agent-runs":
            return httpx.Response(200, json={"data": [{"rid": "x", "phase": "y"}]})
        if req.url.path.startswith("/api/runs/"):
            return httpx.Response(404, json={"error": "nope", "code": "not_found"})
        return orig(req)
    p = _wrap(FakePlatform(), fn)
    ad, _ = make(p, tmp_db)
    _, res = await run_one(ad)
    assert res["status"] == "failed" and res["error"]["code"] == "unavailable"


async def test_report_path_is_found_in_run_events_when_transcript_lacks_it(tmp_db):
    import httpx

    def fn(req, orig):
        if req.url.path.endswith("/events"):
            return httpx.Response(200, text=json.dumps({"type": "tool/output", "output": {"data": {"artifact": FakePlatform.ARTIFACT}}}))
        return orig(req)
    p = _wrap(FakePlatform(transcript_has_report=False), fn)
    ad, _ = make(p, tmp_db)
    _, res = await run_one(ad)
    assert res["status"] == "done" and res["report_artifact"] == FakePlatform.ARTIFACT


async def test_failed_job_can_be_reopened_and_continues_the_same_run(tmp_db, monkeypatch):
    monkeypatch.setenv("SUPERLINE_MATCH_PROJECT_PER_JOB", "0")
    p = FakePlatform(transcript_has_report=False)
    ad, store = make(p, tmp_db)
    jid, res = await run_one(ad)
    assert res["status"] == "failed" and res["error"]["where"] == "find_report"
    p.transcript_has_report = True
    store.update(jid, status="running")                # what scripts/c3_live_check.py --retry-failed does
    await ad.resume()
    await ad.service.wait_idle(5)
    res = await ad.result(jid)
    assert res["status"] == "done" and len(p.dispatches) == 1


async def test_broken_platform_runtime_is_restarted_once(tmp_db):
    """The single runtime retry uses a new project, session and dispatch."""
    p = FakePlatform(broken_runtime_runs=1)
    ad, store = make(p, tmp_db)
    jid, res = await run_one(ad)
    assert res["status"] == "done", res
    assert p.runtime_stops == p.sessions == 2 and p.max_active == 1
    assert p.project_events == [(action, f"proj_{i}") for i in (1, 2) for action in ("create", "stop", "delete")]
    assert list(p.dispatches) == [f"sl-{jid}-1", f"sl-{jid}-2"]


async def test_runtime_retry_budget_survives_server_restart(tmp_db):
    p = FakePlatform(broken_runtime_runs=1, freeze=True)
    original, store = make(p, tmp_db)
    started = await original.start("summary", cat.get(TRIAL), patient=ZHOU)
    jid = started["job_id"]
    retry_dispatch = f"sl-{jid}-2"
    async with asyncio.timeout(5):
        while store.get(jid)["dispatch_id"] != retry_dispatch:
            await asyncio.sleep(0.01)
    await original.aclose()
    p.dispatches[retry_dispatch]["broken"] = True
    restarted, _ = make(p, tmp_db)
    assert await restarted.resume() == 1
    await restarted.service.wait_idle(5)
    assert (await restarted.result(jid))["error"]["code"] == "runtime_session_error"
    assert list(p.dispatches) == [f"sl-{jid}-1", retry_dispatch] and p.projects == []


async def test_project_created_before_a_lost_response_is_cleaned(tmp_db):
    import httpx

    def lose_create_response(req, orig):
        response = orig(req)
        if req.method == "POST" and req.url.path == "/api/projects":
            raise httpx.ReadError("response lost", request=req)
        return response

    p = _wrap(FakePlatform(), lose_create_response)
    ad, _ = make(p, tmp_db)
    _, res = await run_one(ad)
    assert res["status"] == "failed" and res["error"]["code"] == "unavailable"
    assert p.project_events == [("create", "proj_1"), ("stop", "proj_1"), ("delete", "proj_1")]
