import asyncio
import re
from urllib.parse import urlsplit

import httpx

from superline import db, ids
from superline.integrations import matching, trials_catalogue as cat
from superline.tools import trials
from tests.c3_support import FakePlatform, sample_report
from tests.s1_support import DEVICE, OPERATOR, call, client, s1_home

TRIAL = "NCT04972669"
OTHER_TRIAL = "ChiCTR2100042500"


def open_foryou(client):
    entry = urlsplit(client.get("/app/v1/page-link", params={"page": "foryou"}, headers=DEVICE).json()["url"])
    assert client.get(f"{entry.path}?{entry.query}").is_success


def patient_matches(client):
    cards = [client.get("/m/api/foryou", params={"trial_id": tid}) for tid in (TRIAL, OTHER_TRIAL)]
    assert all(response.is_success for response in cards)
    return [match for response in cards if (match := response.json()["trial"]["match"])]


def test_latest_match_per_trial_and_separate_blockers(client, monkeypatch):
    service = trials.adapter().service
    started = asyncio.Event()
    release = asyncio.Event()
    report = sample_report(TRIAL, "ineligible")
    report["rows"][0]["criteria"] = [
        {"kind": "inclusion", "text": "术后时间", "verdict": "not-satisfied", "reason": "超过规定时间。其他资料见报告。"},
        {"kind": "exclusion", "text": "感染", "verdict": "satisfied", "reason": "目前有感染"},
        {"kind": "inclusion", "text": "病理检查", "verdict": "unknown", "missingFact": "病理报告"},
        {"kind": "exclusion", "text": "既往放疗", "verdict": "not-satisfied", "reason": "没有做过放疗"},
    ]
    report["openQuestions"] = [{"fact": "病理报告"}, {"fact": "最近一次检查日期"}]

    class Executor:
        async def execute(self, ctx):
            if ctx.summary == "older attempt":
                raise matching.MatchFailed("follow_run", "test timeout", "run_timeout")
            started.set()
            await release.wait()
            return matching.map_report(report, TRIAL)

    monkeypatch.setattr(service, "executor", Executor())
    open_foryou(client)

    def enqueue(trial_id, summary):
        return client.portal.call(lambda: service.start(summary, cat.get(trial_id), patient="P000043"))["job_id"]

    old = enqueue(TRIAL, "older attempt")
    other = enqueue(OTHER_TRIAL, "older attempt")
    client.portal.call(service.wait_idle, 5)
    assert {run["job_id"] for run in patient_matches(client)} == {old, other}

    latest = enqueue(TRIAL, "latest attempt")
    client.portal.call(lambda: asyncio.wait_for(started.wait(), 5))
    try:
        scoped = call(client, "trial_match_result", {"trial_id": TRIAL})["data"]["runs"]
        assert [(run["job_id"], run["status"]) for run in scoped] == [(latest, "running")]
        assert {run["job_id"] for run in patient_matches(client)} == {latest, other}
    finally:
        client.portal.call(release.set)
    client.portal.call(service.wait_idle, 5)

    runs = call(client, "trial_match_result")["data"]["runs"]
    assert [(run["job_id"], run["status"]) for run in runs] == [(latest, "done"), (other, "failed")]
    match = next(run for run in patient_matches(client) if run["trial_id"] == TRIAL)
    assert match["job_id"] == latest
    assert match["blocks"] == [
        {"label": "不符合", "reason": "超过规定时间。其他资料见报告。"},
        {"label": "碰到排除条件", "reason": "目前有感染"},
    ]
    assert match["open_questions"] == ["病理报告", "最近一次检查日期"]


def test_reset_clears_match_jobs_but_keeps_platform_cleanup(client, monkeypatch):
    service = trials.adapter().service
    active = asyncio.Event()
    cancelled = asyncio.Event()

    class Executor:
        async def execute(self, ctx):
            if ctx.summary == "failed attempt":
                ctx.store.track_project("retired-project", ctx.job_id, "p1")
                raise matching.MatchFailed("follow_run", "test timeout", "run_timeout")
            if ctx.patient != "P000043":
                return matching.map_report(sample_report(TRIAL, "ineligible"), TRIAL)
            ctx.store.track_project("active-project", ctx.job_id, "p2")
            active.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

    monkeypatch.setattr(service, "executor", Executor())

    def enqueue(trial_id, summary, patient="P000043"):
        return client.portal.call(lambda: service.start(summary, cat.get(trial_id), patient=patient))["job_id"]

    old = enqueue(TRIAL, "failed attempt")
    other = enqueue(TRIAL, "another patient", "P000044")
    client.portal.call(service.wait_idle, 5)
    running = enqueue(OTHER_TRIAL, "running attempt")
    client.portal.call(lambda: asyncio.wait_for(active.wait(), 5))
    queued = enqueue(TRIAL, "queued attempt")
    open_foryou(client)
    assert {run["job_id"] for run in patient_matches(client)} == {queued, running}

    assert client.post("/admin/patients/P000043/reseed", json={"seed": None}, headers=OPERATOR).is_success
    client.portal.call(service.wait_idle, 5)
    assert cancelled.is_set()
    assert patient_matches(client) == []
    assert call(client, "trial_match_result")["data"]["runs"] == []
    assert not [m for m in client.get("/app/v1/inbox?wait=0", headers=DEVICE).json()["messages"] if m["kind"] == "trial"]
    assert {row["job_id"] for row in service.store.pending_projects()} == {old, running}
    assert {row[0] for row in service.store.conn.execute("SELECT job_id FROM trial_run_state")} == {other}
    assert service.store.get(other)["status"] == "done"


async def test_reset_retains_cleanup_when_platform_creation_is_in_flight(tmp_db, monkeypatch):
    monkeypatch.setenv("SUPERLINE_MATCH_PROJECT_PER_JOB", "1")
    platform = FakePlatform(delete_failures=1)
    creating, release = asyncio.Event(), asyncio.Event()

    async def handle(request):
        if request.method == "POST" and request.url.path == "/api/projects":
            creating.set()
            await release.wait()
        return platform.handle(request)

    credentials = {"base": "https://platform.test", "username": "test", "password": "test"}
    api = matching.PlatformClient(credentials, transport=httpx.MockTransport(handle))
    store = matching.JobStore(tmp_db)
    adapter = matching.PlatformAdapter(client=api, store=store)
    try:
        job = await adapter.start("test summary", cat.get(TRIAL), patient="P000043")
        await asyncio.wait_for(creating.wait(), 5)
        with db.tx(tmp_db):
            removed = store.delete_patient("P000043")
        assert removed == {job["job_id"]}
        await adapter.service.after_patient_reset(removed)
        release.set()
        await adapter.service.wait_idle(5)
        assert store.get(job["job_id"]) is None and platform.sessions == 0
        assert [row["project_id"] for row in store.pending_projects()] == ["proj_1"]
        assert await adapter.resume() == 0
        await adapter.service.wait_idle(5)
        assert platform.projects == [] and store.pending_projects() == []
    finally:
        release.set()
        await adapter.aclose()


def test_zhou_prescreen_patient_copy_has_no_python_literals(client):
    result = cat.prescreen_patient("P000043")
    assert len(result["trials"]) == len(cat.all_trials())
    forbidden = re.compile(r"[\[\]']|\b(?:None|True|False)\b|他的")
    evidence = []
    for trial in result["trials"]:
        item = trials._fit_item(trial)
        copy = [*item["why"], *item["unknown"], *(value for value in item.values() if isinstance(value, str)),
                trials._next_step(trial["status"])]
        for criterion in trial["checks"]:
            copy.extend(criterion[key] for key in ("text_zh", "evidence_zh", "needs_zh") if criterion[key])
            evidence.append(criterion["evidence_zh"])
        assert all(not forbidden.search(value) for value in copy), (trial["trial_id"], copy)
    assert "你的情况：双羟萘酸曲普瑞林、瑞维鲁胺" in evidence
    assert "你的情况：68 岁" in evidence
    assert "你的情况：最近 PSA 0.03 ng/mL" in evidence
    assert "你的情况：1 分" in evidence
    assert "你的情况：有" in evidence and "你的情况：没有" in evidence
