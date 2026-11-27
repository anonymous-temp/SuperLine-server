"""Per-criterion trial matching on the EviMed platform (C3, docs/contracts/07-integrations.md and
platform-routes.md).

The platform has no matching API: the work is a conversation. `PlatformAdapter` drives it over HTTP as
the dedicated service account — login, an isolated project per attempt, a runtime session in
open-domain mode, wait for the patient-matching plugin to become effective, dispatch one human message
(patient summary + trial id + instruction), follow the run (and the automatic continuation rounds), then
read the `match_report` artifact and map its verdicts.

Matching runs as a background job: `MatchService` keeps jobs in the `trial_runs`
table (plus `trial_run_state` for the platform ids), runs ONE at a time in an asyncio task, queues the
rest, and `resume()` picks unfinished jobs up after a restart without dispatching a second run.

`FakeAdapter` has the same interface and returns a realistic, deterministic result after a short delay.
Never falls back from platform to fake: failures end the job as `failed` with the exact step.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import time
import uuid
from datetime import datetime
from math import ceil, isfinite
from statistics import median
from time import time as wall_time
from typing import Any, Awaitable, Callable

import httpx

from .. import clock, db
from ..config import CONFIG
from .base import Unavailable, response_object

log = logging.getLogger("superline.matching")

PROJECT_NAME = "superline-matching"
INSTRUCTION = ("只评这个试验；不要提问，把缺失事实列在结果里；最后调用 match_report（json）。")
ARTIFACT_RE = re.compile(r"/api/vcr/studies/[^/\"'\s\\]+/matching/native/[^/\"'\s\\]+/reports/[^/\"'\s\\.]+\.json")
TERMINAL_OK = {"completed", "complete", "succeeded", "success", "done", "finished"}
TERMINAL_BAD = {"failed", "error", "errored", "cancelled", "canceled", "stopped", "timeout", "timed_out", "needs-attention", "aborted", "interrupted"}
VERDICTS = {"eligible": "eligible", "ineligible": "ineligible", "uncertain": "uncertain", "not-assessed": "uncertain"}
CRIT = {"satisfied": "met", "not-satisfied": "not_met", "unknown": "uncertain"}
EFFECTS = ("pass", "blocks", "unknown")
FAILURE_MESSAGES = {
    "vcr_not_enabled": "试验核对暂时用不了。",
    "unavailable": "试验核对暂时用不了，等会儿再试。",
    "runtime_limit_exceeded": "核对的人有点多，等会儿再试。",
    "runtime_cleanup_pending": "上一次核对还没收尾，等会儿再试。",
    "project_limit_exceeded": "核对的人有点多，等会儿再试。",
    "agent_run_active": "核对的人有点多，等会儿再试。",
    "run_timeout": "这次核对太久没结果，等会儿再试。",
    "report_missing": "这次没核对出结果，可以再试一次。",
}

DONE_HOOKS: list[Callable[[dict], Any]] = []     # called with the finished job dict (done or failed)


class MatchFailed(Exception):
    """A match job cannot continue. `where` names the step, `code` the platform error code when there is one."""

    def __init__(self, where: str, message: str, code: str | None = None, retry: bool = False,
                 *, transient: bool = False):
        super().__init__(f"{where}: {message}")
        self.where, self.message, self.code, self.retry, self.transient = where, message, code, retry, transient

    def as_dict(self) -> dict:
        return {"where": self.where, "message": self.message, "code": self.code}


class PlatformConnectionTimeout(Unavailable):
    """A connect or read timeout that may clear without changing the platform run."""


# ---------------------------------------------------------------- job store (trial_runs + trial_run_state)

STATE_DDL = """CREATE TABLE IF NOT EXISTS trial_run_state (
  job_id TEXT PRIMARY KEY, summary TEXT NOT NULL, project_id TEXT, session_id TEXT, run_id TEXT, dispatch_id TEXT,
  round INTEGER NOT NULL DEFAULT 0, phase TEXT NOT NULL DEFAULT 'queued', error_json TEXT, progress_json TEXT, updated_at TEXT NOT NULL)"""
STATE_COLS = {"summary", "project_id", "session_id", "run_id", "dispatch_id", "round", "phase", "error_json", "progress_json"}
PROJECT_DDL = """CREATE TABLE IF NOT EXISTS trial_project_cleanup (
  name TEXT PRIMARY KEY, job_id TEXT NOT NULL, project_id TEXT,
  runtime_stopped INTEGER NOT NULL DEFAULT 0, delete_project INTEGER NOT NULL)"""


INPUT_DDL = """CREATE TABLE IF NOT EXISTS trial_run_inputs (
  job_id TEXT PRIMARY KEY REFERENCES trial_runs(job_id) ON DELETE CASCADE,
  facts_version TEXT NOT NULL, criteria_version TEXT NOT NULL, trial_json TEXT NOT NULL)"""


def review_facts_version(patient):
    from .. import ledger, points
    from .trials_v2.screening import CLINICAL_GROUPS, CLINICAL_POINTS, digest

    extra = {"x_pads", "point_2", "point_3", "point_22", "point_56", "point_632", "point_643"}
    rows = ledger.facts(patient, until=clock.real.iso())
    return digest([tuple(row.get(key) for key in ("id", "point", "value", "observed_at", "source_kind"))
                   for row in rows if row["point"] in CLINICAL_POINTS | ledger.LAB_POINTS | extra
                   or (row["point"] in points.ALL and points.ALL[row["point"]].group in CLINICAL_GROUPS)])


def review_criteria_version(trial, row):
    from .trials_v2.records import digest

    registry = {key: row.get(key) for key in ("eligibility", "eligibility_meta", "eligibility_text_en")} if row else {}
    structured = {key: (trial or {}).get(key) for key in ("criteria", "checks", "unresolved")}
    return digest([registry, structured])


def review_is_current(job, facts_version, criteria_version):
    return job is not None and (
        job.get("facts_version"), job.get("criteria_version")
    ) == (facts_version, criteria_version)


class JobStore:
    def __init__(self, conn=None):
        self._conn = conn

    @property
    def conn(self):
        c = self._conn or db.connect()
        c.execute(STATE_DDL)
        c.execute(PROJECT_DDL)
        c.execute(INPUT_DDL)
        return c

    def create(self, patient: str, trial_id: str, summary: str, *, review=None) -> str:
        job_id = "tm_" + secrets.token_hex(6)
        now = clock.real.iso()
        c = self.conn
        c.execute("SAVEPOINT trial_run_create")
        try:
            c.execute("INSERT INTO trial_runs(job_id, patient, trial_id, status, result_json, started_at, finished_at) VALUES (?,?,?,?,?,?,NULL)",
                      (job_id, patient, trial_id, "queued", None, now))
            c.execute("INSERT INTO trial_run_state(job_id, summary, updated_at) VALUES (?,?,?)", (job_id, summary, now))
            if review:
                c.execute("INSERT INTO trial_run_inputs VALUES (?,?,?,?)", (job_id, *review))
        except BaseException:
            c.execute("ROLLBACK TO trial_run_create")
            raise
        finally:
            c.execute("RELEASE trial_run_create")
        return job_id

    def get(self, job_id: str) -> dict | None:
        r = self.conn.execute(
            "SELECT r.*, s.summary, s.project_id, s.session_id, s.run_id, s.dispatch_id, s.round, s.phase, s.error_json, s.progress_json, "
            "i.facts_version, i.criteria_version, i.trial_json FROM trial_runs r "
            "LEFT JOIN trial_run_state s USING(job_id) LEFT JOIN trial_run_inputs i USING(job_id) WHERE r.job_id=?", (job_id,)).fetchone()
        return self._row(r)

    @staticmethod
    def _row(r) -> dict | None:
        if r is None:
            return None
        d = dict(r)
        d["result"] = json.loads(d.pop("result_json")) if d.get("result_json") else None
        d["error"] = json.loads(d.pop("error_json")) if d.get("error_json") else None
        d["progress"] = json.loads(d.pop("progress_json")) if d.get("progress_json") else {}
        d["trial_snapshot"] = json.loads(d.pop("trial_json", None) or "null")
        return d

    def update(self, job_id: str, status: str | None = None, result: dict | None = None, finished: bool = False, **state):
        c = self.conn
        if status is not None or result is not None or finished:
            sets, args = [], []
            if status is not None:
                sets.append("status=?"); args.append(status)
            if result is not None:
                sets.append("result_json=?"); args.append(json.dumps(result, ensure_ascii=False))
            if finished:
                sets.append("finished_at=?"); args.append(clock.real.iso())
            c.execute(f"UPDATE trial_runs SET {', '.join(sets)} WHERE job_id=?", (*args, job_id))
        cols = {}
        for k, v in state.items():
            if k == "error":
                cols["error_json"] = json.dumps(v, ensure_ascii=False) if v is not None else None
            elif k == "progress":
                cols["progress_json"] = json.dumps(v, ensure_ascii=False)
            elif k in STATE_COLS:
                cols[k] = v
            else:
                raise KeyError(k)
        if cols:
            c.execute(f"UPDATE trial_run_state SET {', '.join(f'{k}=?' for k in cols)}, updated_at=? WHERE job_id=?",
                      (*cols.values(), clock.real.iso(), job_id))

    def open_jobs(self) -> list[dict]:
        ids_ = [r[0] for r in self.conn.execute("SELECT job_id FROM trial_runs WHERE status IN ('queued','running') ORDER BY started_at, rowid")]
        return [self.get(i) for i in ids_]

    def track_project(self, name: str, job_id: str, project_id: str | None = None, *, delete_project: bool = True):
        self.conn.execute(
            "INSERT INTO trial_project_cleanup(name, job_id, project_id, delete_project) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET project_id=coalesce(excluded.project_id, project_id)",
            (name, job_id, project_id, delete_project),
        )

    def pending_projects(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT p.* FROM trial_project_cleanup p LEFT JOIN trial_runs r USING(job_id) "
            "LEFT JOIN trial_run_state s USING(job_id) "
            "WHERE coalesce(r.status, '') NOT IN ('queued', 'running') "
            "OR (p.project_id IS NOT NULL AND p.project_id IS NOT s.project_id) "
            "ORDER BY p.rowid")
        return [dict(row) for row in rows]

    def record_runtime_stopped(self, name: str):
        self.conn.execute("UPDATE trial_project_cleanup SET runtime_stopped=1 WHERE name=?", (name,))

    def forget_project(self, name: str):
        self.conn.execute("DELETE FROM trial_project_cleanup WHERE name=?", (name,))

    def for_patient(self, patient: str, trial_id: str | None = None, *, latest_only=False) -> list[dict]:
        source, args = "FROM trial_runs WHERE patient=?", [patient]
        if trial_id:
            source += " AND trial_id=?"
            args.append(trial_id)
        order = "ORDER BY started_at DESC, rowid DESC"
        if latest_only:
            source = (f"FROM (SELECT job_id, started_at, rowid, "
                      f"ROW_NUMBER() OVER (PARTITION BY trial_id {order}) AS rank {source}) WHERE rank=1")
        return [self.get(row[0]) for row in self.conn.execute(f"SELECT job_id {source} {order}", args)]

    def completed_review(self, patient, trial_id, facts_version, criteria_version):
        row = self.conn.execute(
            "SELECT r.job_id FROM trial_runs r JOIN trial_run_inputs i USING(job_id) "
            "WHERE r.patient=? AND r.trial_id=? AND r.status='done' AND i.facts_version=? AND i.criteria_version=? "
            "ORDER BY r.started_at DESC, r.rowid DESC LIMIT 1",
            (patient, trial_id, facts_version, criteria_version),
        ).fetchone()
        return self.get(row[0]) if row else None

    def delete_patient(self, patient: str) -> set[str]:
        """Remove patient-owned rows inside the reset transaction. Project cleanup owns its own rows."""
        c = self.conn
        job_ids = {row[0] for row in c.execute("SELECT job_id FROM trial_runs WHERE patient=?", (patient,))}
        for row in c.execute("SELECT r.job_id, s.project_id FROM trial_runs r JOIN trial_run_state s USING(job_id) "
                             "WHERE r.patient=? AND r.status='running' AND s.project_id IS NOT NULL "
                             "AND NOT EXISTS (SELECT 1 FROM trial_project_cleanup p WHERE p.project_id=s.project_id)",
                             (patient,)):
            # Shared-project mode ordinarily keeps the runtime alive for the next job.
            self.track_project(f"{PROJECT_NAME}-{row['project_id']}", row["job_id"], row["project_id"], delete_project=False)
        c.execute("DELETE FROM trial_run_state WHERE job_id IN (SELECT job_id FROM trial_runs WHERE patient=?)", (patient,))
        c.execute("DELETE FROM trial_run_inputs WHERE job_id IN (SELECT job_id FROM trial_runs WHERE patient=?)", (patient,))
        c.execute("DELETE FROM trial_runs WHERE patient=?", (patient,))
        return job_ids

    def duration_estimate(self) -> int:
        rows = self.conn.execute(
            "SELECT started_at, finished_at, json_extract(result_json, '$.duration_s') AS duration_s "
            "FROM trial_runs WHERE status='done' AND finished_at IS NOT NULL ORDER BY finished_at DESC, rowid DESC"
        )
        durations = []
        for row in rows:
            elapsed = row["duration_s"]
            if elapsed is None:
                # Old jobs only recorded simulated timestamps.
                try:
                    elapsed = (datetime.fromisoformat(row["finished_at"]) -
                               datetime.fromisoformat(row["started_at"])).total_seconds()
                except (ValueError, TypeError):
                    continue
            if isinstance(elapsed, (int, float)) and isfinite(elapsed) and elapsed > 0:
                durations.append(elapsed)
                if len(durations) == 5:
                    break
        return max(3, min(30, ceil(median(durations) / 60))) if durations else 5


# ---------------------------------------------------------------- service: queue, one at a time, resume

class JobContext:
    """What an executor gets: the persisted job and a way to persist progress."""

    def __init__(self, store: JobStore, job: dict, trial: dict):
        self.store, self.job, self.trial = store, job, trial

    @property
    def job_id(self) -> str:
        return self.job["job_id"]

    @property
    def patient(self) -> str:
        return self.job["patient"]

    @property
    def summary(self) -> str:
        return self.job["summary"]

    def save(self, **state) -> None:
        self.store.update(self.job_id, **state)
        for k, v in state.items():
            if k in ("error", "progress"):
                self.job["error" if k == "error" else "progress"] = v
            else:
                self.job[k] = v


class MatchService:
    """Runs jobs one at a time on `executor.execute(ctx) -> result dict`."""

    def __init__(self, executor, store: JobStore | None = None, trial_lookup: Callable[[str], dict | None] | None = None):
        self.executor = executor
        self.store = store or JobStore()
        self._trial = trial_lookup or self._default_trial
        self._task: asyncio.Task | None = None
        self._execution: asyncio.Task | None = None
        self._idle = asyncio.Event()
        self._idle.set()
        self.current: str | None = None

    @staticmethod
    def _default_trial(tid: str) -> dict | None:
        from . import trials_catalogue
        return trials_catalogue.get(tid)

    def _ensure_worker(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._worker(), name="trial-match-worker")
        self._idle.clear()

    async def start(self, patient_summary: str, trial: dict, *, patient: str) -> dict:
        from . import trials_v2

        tid = trial["trial_id"]
        row = trials_v2.catalogue().get(tid)
        frozen = {**trial, "registry_eligibility": {key: row.get(key) for key in
                  ("eligibility", "eligibility_meta", "eligibility_text_en")} if row else {}}
        review = (review_facts_version(patient), review_criteria_version(trial, row),
                  json.dumps(frozen, ensure_ascii=False))
        job_id = self.store.create(patient, tid, patient_summary, review=review)
        self._ensure_worker()
        return {"job_id": job_id, "status": "queued", "queue_position": self.queue_position(job_id)}

    def queue_position(self, job_id: str) -> int:
        """0 = running now (or next), 1 = one job ahead, ..."""
        pos = 0
        for j in self.store.open_jobs():
            if j["job_id"] == job_id:
                return pos
            pos += 1
        return 0

    async def result(self, job_id: str) -> dict:
        j = self.store.get(job_id)
        if j is None:
            raise KeyError(job_id)
        return public_result(j)

    async def resume(self) -> int:
        """Resume unfinished jobs and retry cleanup even when there are no open jobs."""
        n = len(self.store.open_jobs())
        if n or (getattr(self.executor, "cleanup_pending", None) and self.store.pending_projects()):
            self._ensure_worker()
        return n

    async def after_patient_reset(self, job_ids: set[str]) -> None:
        if self.current in job_ids and self._execution is not None:
            self._execution.cancel()
        await self.resume()

    async def wait_idle(self, timeout: float = 30) -> None:
        await asyncio.wait_for(self._idle.wait(), timeout)

    async def shutdown(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    async def _worker(self) -> None:
        cleanup = getattr(self.executor, "cleanup_pending", None)
        if cleanup:
            await cleanup(self.store)
        while True:
            jobs = self.store.open_jobs()
            if not jobs:                      # check-and-exit is synchronous: start() can never miss a live worker
                self._idle.set()
                return
            # a job that was already running (restart) goes first
            job = next((j for j in jobs if j["status"] == "running"), jobs[0])
            await self._run(job)
            if cleanup:
                await cleanup(self.store)

    async def _run(self, job: dict) -> None:
        jid = job["job_id"]
        self.current = jid
        trial = job["trial_snapshot"] or self._trial(job["trial_id"]) or {"trial_id": job["trial_id"]}
        progress = job["progress"]
        start = progress.get("started_wall") or wall_time()
        progress["started_wall"] = start
        self.store.update(jid, status="running", progress=progress)
        job["status"] = "running"
        ctx = JobContext(self.store, job, trial)
        self._execution = asyncio.create_task(self.executor.execute(ctx))
        try:
            result = await self._execution
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise                               # shutdown: stays `running`, resume() continues
        except MatchFailed as e:
            self._fail(ctx, e.as_dict())
        except Unavailable as e:
            self._fail(ctx, {"where": "platform", "message": str(e), "code": "unavailable"})
        except Exception as e:                      # noqa: BLE001 - a job must always end in a recorded state
            log.exception("match job %s crashed", jid)
            self._fail(ctx, {"where": "internal", "message": f"{type(e).__name__}: {e}", "code": None})
        else:
            result = dict(result, status="done", finished_at=clock.real.iso(), duration_s=wall_time() - start)
            self.store.update(jid, status="done", result=result, finished=True, phase="done")
            self._hooks(jid)
        finally:
            self._execution = None
            self.current = None

    def _fail(self, ctx: JobContext, err: dict) -> None:
        log.warning("match job %s failed at %s (%s): %s", ctx.job_id, err["where"], err.get("code"), err["message"])
        err = {"where": err["where"], "code": err.get("code"), "message": failure_message(err.get("code"))}
        res = {"status": "failed", "error": err, "finished_at": clock.real.iso()}
        self.store.update(ctx.job_id, status="failed", result=res, finished=True, phase="failed", error=err)
        self._hooks(ctx.job_id)

    def _hooks(self, job_id: str) -> None:
        job = self.store.get(job_id)
        if job is None:
            return                                  # reset may have removed a just-finished job
        for fn in list(DONE_HOOKS):
            try:
                r = fn(job)
                if asyncio.iscoroutine(r):
                    asyncio.get_running_loop().create_task(r)
            except Exception:                      # noqa: BLE001
                log.exception("match completion hook failed")


def public_result(j: dict) -> dict:
    """The `MatchingAdapter.result` shape: {status, verdict?, criteria?, finished_at?} plus ids."""
    res = j.get("result") or {}
    out = {"job_id": j["job_id"], "trial_id": j["trial_id"], "patient": j["patient"], "status": j["status"],
           "started_at": j["started_at"], "phase": j.get("phase")}
    if j["status"] == "done":
        out.update({k: res.get(k) for k in ("verdict", "criteria", "counts", "open_questions", "finished_at", "rounds", "recommendation", "report_artifact")})
        counts = res.get("counts") or {}
        criteria = res.get("criteria") or []
        registry = (j.get("trial_snapshot") or {}).get("registry_eligibility", {})
        criteria = [
            {**c, "text": _registered_text(c["text"], c["kind"], registry),
             "evidence": review_display_text(c.get("evidence"), c["kind"]),
             "needs": review_display_text(c.get("needs"), c["kind"])}
            for c in criteria
        ]
        out["criteria"] = criteria
        out["open_questions"] = review_display_value(out["open_questions"])
        if not all(effect in counts for effect in EFFECTS) or any("effect" not in c for c in criteria):
            criteria = [dict(c, effect=_criterion_effect(c["kind"], c["verdict"])) for c in criteria]
            out["criteria"] = criteria
            out["counts"] = {"total": len(criteria), **counts, **_effect_counts(criteria)}
    elif j["status"] == "failed":
        out.update({"error": res.get("error") or j.get("error"), "finished_at": res.get("finished_at") or j.get("finished_at")})
    return out


# ---------------------------------------------------------------- mapping the match_report

def _criterion_effect(kind: str, verdict: str) -> str:
    if verdict == "uncertain":
        return "unknown"
    return "pass" if (verdict == "met") == (kind == "inclusion") else "blocks"


def _effect_counts(criteria: list[dict]) -> dict:
    return {effect: sum(c["effect"] == effect for c in criteria) for effect in EFFECTS}


def _first(d: dict, *keys, default=None):
    for k in keys:
        if d.get(k) not in (None, ""):
            return d[k]
    return default


CRITERION_LABEL = re.compile(r"第\s*([1-9][0-9]{0,5})\s*条\s*(入选|纳入|排除)\s*标准")
CRITERION_REFERENCE = re.compile(r"(?<![A-Za-z0-9_])criterion\s*:\s*([0-9]+)", re.I)
EVIDENCE_REFERENCE = re.compile(r"(?<![A-Za-z0-9_])e:\d+(?:\.\d+)*", re.I)


def _criterion_label(number, kind):
    labels = {"inclusion": "入选", "exclusion": "排除", "入选": "入选", "排除": "排除"}
    kind_label = labels.get(kind, "") if isinstance(kind, str) else ""
    return f"第 {number} 条{kind_label}标准"


def review_display_text(text, kind=None):
    if not isinstance(text, str):
        return text
    text = CRITERION_REFERENCE.sub(lambda match: _criterion_label(match[1], kind), text)
    return EVIDENCE_REFERENCE.sub("相关依据", text)


def review_display_value(value, kind=None):
    """Remove platform references from trial card text, including previously saved cards."""
    if isinstance(value, dict):
        kind = value.get("kind", kind)
        return {key: review_display_value(item, kind) for key, item in value.items()}
    if isinstance(value, list):
        return [review_display_value(item, kind) for item in value]
    return review_display_text(value, kind)


def _registered_text(text, kind, registry):
    if reference := CRITERION_REFERENCE.fullmatch(text.strip()):
        text = _criterion_label(reference[1], kind)
    label = CRITERION_LABEL.fullmatch(text.strip())
    if label and (label[2] == "排除") == (kind == "exclusion"):
        originals = (registry.get("eligibility") or {}).get(kind) or []
        index = int(label[1]) - 1
        if index < len(originals):
            text = originals[index]
    return review_display_text(text, kind)


def failure_message(code):
    return FAILURE_MESSAGES.get(code, "这次没核对完，等会儿再试。")


def criterion_needs(trial, criterion_id, text, kind):
    from .trials_catalogue import ATTR_NEEDS

    criteria = (trial or {}).get("checks", []) + (trial or {}).get("unresolved", [])
    normalized = re.sub(r"[^\w]", "", text.casefold())
    needs = []
    for criterion in criteria:
        source = re.sub(r"[^\w]", "", (criterion.get("source") or "").casefold())
        if criterion_id == criterion.get("id") or (normalized and normalized in source and criterion["kind"] == kind):
            need = criterion.get("needs_zh") or ATTR_NEEDS.get(criterion.get("attr"))
            if need and need not in needs:
                needs.append(need)
    return "、".join(needs) or "这条要研究医生看资料来定"


def map_report(report: dict, trial_id: str, trial: dict | None = None) -> dict:
    """match_report JSON → {verdict, criteria[], counts, open_questions[]}.

    Per criterion: verdict met | not_met | uncertain (the statement as written); effect pass | blocks |
    unknown (what it means for joining: an exclusion that is met blocks). `needs` = the missing fact."""
    rows = report.get("rows") if isinstance(report, dict) else None
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise Unavailable("matching report has an invalid rows list")
    row = next((r for r in rows if r.get("trialId") == trial_id), None)
    if row is None:
        raise MatchFailed("map_report", "the match_report has no row for this trial", "report_missing")
    criteria = row.get("criteria")
    eligibility = row.get("clinicalEligibility")
    if not isinstance(eligibility, str) or eligibility not in VERDICTS or not isinstance(criteria, list):
        raise Unavailable("matching report has invalid verdicts or criteria")
    texts = {}
    for c in (trial or {}).get("checks", []) + (trial or {}).get("unresolved", []):
        if c.get("id") is not None:
            texts[str(c["id"])] = c.get("source")
    out, na = [], 0
    positions = {"inclusion": 0, "exclusion": 0}
    registry = (trial or {}).get("registry_eligibility", {})
    for i, c in enumerate(criteria, 1):
        v = c.get("verdict") if isinstance(c, dict) else None
        kind = c.get("kind") if isinstance(c, dict) and c.get("kind") == "exclusion" else "inclusion"
        positions[kind] += 1
        if v == "not-applicable":
            na += 1
            continue
        if not isinstance(v, str) or v not in CRIT:
            raise Unavailable("matching report has an invalid criterion verdict")
        verdict = CRIT[v]
        text = _first(c, "text", "criterionText", "criterion", "statement", "label", "title", default=None)
        if isinstance(text, dict):
            text = _first(text, "text", "original", "en", default=None)
        # Platform labels are numbered within the inclusion or exclusion section.
        label = _criterion_label(positions[kind], kind)
        criterion_id = c.get("criterionId")
        reference = CRITERION_REFERENCE.fullmatch(str(text or criterion_id or "").strip())
        if not text or reference or text == criterion_id:
            original = _registered_text(label, kind, registry)
            fallback = _criterion_label(reference[1], kind) if reference else label
            source = texts.get(str(criterion_id)) if not text else None
            text = original if original != label else (source or fallback)
        else:
            text = _registered_text(str(text), kind, registry)
        needs = _first(c, "missingFact", "missing_fact", "needs")
        if verdict == "uncertain" and (not isinstance(needs, str) or not needs.strip()):
            needs = criterion_needs(trial, criterion_id, str(text), kind)
        effect = _criterion_effect(kind, verdict)
        out.append({"id": str(criterion_id or f"criterion:{i}"), "text": review_display_text(str(text), kind),
                    "kind": kind, "verdict": verdict, "effect": effect,
                    "evidence": review_display_text(str(_first(c, "reason", "evidence", default="")), kind),
                    "needs": review_display_text(needs, kind),
                    "basis": c.get("basis")})
    counts = {"met": sum(1 for c in out if c["verdict"] == "met"), "not_met": sum(1 for c in out if c["verdict"] == "not_met"),
              "uncertain": sum(1 for c in out if c["verdict"] == "uncertain"), "not_applicable": na, "total": len(out),
              **_effect_counts(out)}
    verdict = VERDICTS[eligibility]
    questions = report.get("openQuestions", [])
    unresolved = row.get("unresolvedFacts", [])
    if not isinstance(questions, list) or not isinstance(unresolved, list):
        raise Unavailable("matching report has invalid open questions")
    oq = [q.get("fact") if isinstance(q, dict) else str(q) for q in questions] or unresolved
    rec = row.get("recommendation") or {}
    if not isinstance(rec, dict):
        raise Unavailable("matching report has an invalid recommendation")
    return {"verdict": verdict, "criteria": out, "counts": counts, "open_questions": review_display_value(oq),
            "recommendation": {"priority": rec.get("priority"), "rationale": rec.get("rationale")} if rec else None,
            "report_state": row.get("state")}


# ---------------------------------------------------------------- platform client

class PlatformClient:
    """Cookie-session client for the platform: logs in once, re-logs in on 401, adds CSRF + request ids."""

    def __init__(self, creds: dict | Callable[[], dict], transport: httpx.AsyncBaseTransport | None = None, timeout: float = 60):
        self._creds = creds
        self._transport = transport
        self._timeout = timeout
        self._http: httpx.AsyncClient | None = None
        self.csrf: str | None = None
        self.base: str | None = None
        self.project: str | None = None      # sent as X-Open-Science-Project on every call once known
        self.log: list[str] = []

    def _credentials(self) -> dict:
        c = self._creds() if callable(self._creds) else self._creds
        if not c or not all(c.get(k) for k in ("base", "username", "password")):
            raise Unavailable("现在取不到平台账号，试验逐条核对暂时不能用")
        return c

    async def login(self) -> None:
        c = self._credentials()
        self.base = c["base"].rstrip("/")
        if self._http is not None:
            await self._http.aclose()
        self._http = httpx.AsyncClient(base_url=self.base, transport=self._transport, timeout=self._timeout)
        try:
            r = await self._http.post("/api/auth/login", json={"username": c["username"], "password": c["password"]},
                                      headers={"X-Request-Id": _rid()})
            if r.status_code != 200:
                raise MatchFailed("login", f"HTTP {r.status_code} {_code(r)}", _code(r), transient=r.is_server_error)
            token = response_object(r).get("csrfToken")
            if not isinstance(token, str) or not token:
                raise Unavailable("matching login response is missing a CSRF token")
        except (httpx.ConnectTimeout, httpx.ReadTimeout) as e:
            await self.aclose()
            raise PlatformConnectionTimeout(f"平台连不上（{type(e).__name__}）") from None
        except httpx.HTTPError as e:
            await self.aclose()
            raise Unavailable(f"平台连不上（{type(e).__name__}）") from None
        except (Unavailable, MatchFailed):
            await self.aclose()
            raise
        self.csrf = token

    async def request(self, method: str, path: str, *, where: str, json_body=None, params=None, headers=None,
                      ok: tuple[int, ...] = (200, 201, 202), stream_seconds: float | None = None,
                      project_scoped: bool = True) -> httpx.Response:
        if self._http is None:
            await self.login()
        for attempt in (0, 1):
            project = {"X-Open-Science-Project": self.project} if project_scoped and self.project else {}
            h = {"X-Request-Id": _rid(), **project, **(headers or {})}
            if method.upper() not in ("GET", "HEAD", "OPTIONS"):
                h["X-Open-Science-CSRF"] = self.csrf or ""
            try:
                r = await self._http.request(method, path, json=json_body, params=params, headers=h)
            except (httpx.ConnectTimeout, httpx.ReadTimeout) as e:
                raise PlatformConnectionTimeout(f"平台连不上（{type(e).__name__}）") from None
            except httpx.HTTPError as e:
                raise Unavailable(f"平台连不上（{type(e).__name__}）") from None
            if r.status_code == 401 and attempt == 0:
                await self.login()
                continue
            break
        rid = r.headers.get("X-Open-Science-Request-Id")
        if rid:
            self.log.append(f"{method} {path} {r.status_code} {rid}")
        if r.status_code not in ok:
            raise MatchFailed(where, f"HTTP {r.status_code} {_code(r)} {_msg(r)}".strip(), _code(r),
                              retry=r.status_code in (423, 429, 502, 503), transient=r.is_server_error)
        return r

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None


def _rid() -> str:
    return "slc3-" + uuid.uuid4().hex[:12]


def _json(r: httpx.Response):
    try:
        return r.json()
    except ValueError:
        return {}


def _code(r: httpx.Response) -> str | None:
    j = _json(r)
    return j.get("code") if isinstance(j, dict) else None


def _msg(r: httpx.Response) -> str:
    j = _json(r)
    m = j.get("error") if isinstance(j, dict) else None
    return str(m)[:160] if isinstance(m, str) else ""


def _response_id(data):
    value = data.get("id")
    if type(value) not in (str, int) or value == "":
        raise Unavailable("matching platform response is missing its id")
    return str(value)


def _is_project_limit(exc: MatchFailed) -> bool:
    if exc.code in {"project_limit", "project_limit_exceeded", "project_limit_reached",
                    "project_quota_exceeded", "too_many_projects", "max_projects_reached"}:
        return True
    message = exc.message.casefold()
    return (bool(re.search(r"too many projects|projects?.{0,25}(?:limit|quota)|(?:limit|maximum).{0,25}projects?", message))
            or ("项目" in message and any(word in message for word in ("已满", "上限", "最多", "最大"))))


# ---------------------------------------------------------------- the platform conversation

def dispatch_text(summary: str, trial: dict) -> str:
    tid = trial["trial_id"]
    text = (f"请用患者匹配评估下面这位患者是否符合试验 {tid} 的入选和排除标准。{INSTRUCTION}\n"
            f"试验：{tid}（{trial.get('title', '')}）\n患者摘要：{summary}")
    eligibility = {key: value for key, value in trial.get("registry_eligibility", {}).items() if value}
    if eligibility:
        text += "\n本次核对依据的登记条件：" + json.dumps(eligibility, ensure_ascii=False)
    return text


def _status(run: dict) -> str:
    return str(_first(run, "status", "state", default="")).lower()


END_KEYS = ("endedAt", "finishedAt", "completedAt", "ended_at", "finished_at", "completed_at")


def _is_terminal(run: dict) -> bool:
    st = _status(run)
    return st in TERMINAL_OK or st in TERMINAL_BAD or any(run.get(k) for k in END_KEYS)


def _is_bad(run: dict) -> bool:
    return _status(run) in TERMINAL_BAD or (bool(run.get("error")) and _is_terminal(run))


class PlatformExecutor:
    """The conversation flow. Every phase is persisted so a restart continues instead of starting over."""

    def __init__(self, client: PlatformClient, *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 poll_s: float = 60, plugin_timeout_s: float = 900, run_timeout_s: float = 4 * 3600,
                 outage_timeout_s: float = 300,
                 grace_polls: int = 2, session_retry_s: float = 5, plugin_step_s: float = 10,
                 on_report: Callable[[dict], None] | None = None):
        self.client, self.sleep = client, sleep
        self.poll_s, self.plugin_timeout_s, self.run_timeout_s = poll_s, plugin_timeout_s, run_timeout_s
        self.outage_timeout_s = outage_timeout_s
        self.grace_polls, self.session_retry_s, self.plugin_step_s = grace_polls, session_retry_s, plugin_step_s
        self.on_report = on_report                  # e.g. keep the raw report next to a live check
        self.project_per_job = os.environ.get("SUPERLINE_MATCH_PROJECT_PER_JOB", "1") == "1"
        self._stopped_shared: str | None = None

    async def execute(self, ctx: JobContext) -> dict:
        c = self.client
        project_id = ctx.job.get("project_id")
        isolated = ctx.job["progress"].get("isolated_project", False)
        if project_id and not isolated and ctx.job["progress"].get("project_owner") != ctx.patient:
            # Resume a legacy shared job in its own project and session.
            ctx.store.track_project(PROJECT_NAME, ctx.job_id, project_id, delete_project=False)
            self._reset_attempt(ctx, isolated=True)
            project_id = None
        elif ctx.job.get("phase") == "failed" and isolated:
            # An operator can reopen a failed job after its old project has already been retired.
            self._reset_attempt(ctx, isolated=True)
            project_id = None
        if not project_id:
            me = response_object(await c.request("GET", "/api/me", where="check_features", project_scoped=False))
            features = me.get("features")
            if not isinstance(features, dict):
                raise Unavailable("matching platform response is missing feature flags")
            if not features.get("vcr"):
                raise MatchFailed("check_features", "this account has no patient-matching (vcr) feature on the platform", "vcr_not_enabled")
            project_id = await self._project(ctx)
        while True:
            c.project = project_id
            progress = ctx.job["progress"]
            isolated = progress.get("isolated_project", False)
            if self.project_per_job and not isolated:
                ctx.store.track_project(PROJECT_NAME, ctx.job_id, project_id, delete_project=False)
            session_id = ctx.job.get("session_id")
            if not session_id:
                await self._require_stopped(ctx.store)
                session_id = await self._session(ctx, project_id)
            if ctx.job.get("phase") not in ("plugin", "dispatched", "following", "reading"):
                await self._plugin(ctx, project_id, session_id)
            if not ctx.job.get("run_id"):
                await self._dispatch(ctx, session_id, progress.get("attempt", 1))
            try:
                await self._follow(ctx, session_id)
            except MatchFailed as e:
                retried = progress.get("runtime_retried", (ctx.job.get("dispatch_id") or "").endswith("-2"))
                if e.code != "runtime_session_error" or retried:
                    raise
                if isolated or self.project_per_job:
                    # Detach first so cleanup can retire this attempt across a process restart.
                    self._reset_attempt(ctx, isolated=True, runtime_retried=True)
                    project_id = await self._project(ctx)
                else:
                    await self._restart_runtime(project_id)
                    self._reset_attempt(ctx, isolated=False, runtime_retried=True)
                continue
            return await self._read(ctx, session_id)

    @staticmethod
    def _reset_attempt(ctx: JobContext, *, isolated: bool, runtime_retried: bool = False) -> None:
        ctx.save(project_id=None if isolated else ctx.job["project_id"], session_id=None, run_id=None,
                 dispatch_id=None, phase="queued" if isolated else "project", round=0, error=None,
                 progress={"started_wall": ctx.job["progress"].get("started_wall"),
                           "attempt": ctx.job["progress"].get("attempt", 1) + 1,
                           "isolated_project": isolated, "runtime_retried": runtime_retried})

    async def _stop_runtime(self, project_id: str) -> None:
        try:
            await self.client.request("POST", "/api/commands/stop_runtime", where="stop_runtime", json_body={},
                                      headers={"X-Open-Science-Project": project_id}, ok=(200, 201, 202, 204))
        except MatchFailed as exc:
            if exc.code not in {"project_not_found", "runtime_not_found", "runtime_not_running"}:
                raise

    async def _restart_runtime(self, project_id: str) -> None:
        try:
            await self._stop_runtime(project_id)
        except MatchFailed:
            pass
        await self.sleep(self.session_retry_s)

    async def cleanup_pending(self, store: JobStore) -> bool:
        all_stopped = True
        for project in store.pending_projects():
            name, pid = project["name"], project["project_id"]
            if pid is None:
                # The process or response may have been lost while creating the project.
                try:
                    found = self._find_project(await self._projects(), name)
                    pid = _response_id(found) if found is not None else None
                except (MatchFailed, Unavailable) as exc:
                    log.warning("match project %s cleanup could not resolve project: %s", name, exc)
                    continue
                if pid is None:
                    store.forget_project(name)
                    continue
                store.track_project(name, project["job_id"], pid)
            if not project["runtime_stopped"]:
                try:
                    await self._stop_runtime(pid)
                except (MatchFailed, Unavailable) as exc:
                    log.warning("match project %s stop_runtime failed: %s", pid, exc)
                    all_stopped = False
                    continue
                store.record_runtime_stopped(name)
            if project["delete_project"]:
                try:
                    # The platform deletes a project only with its exact id echoed back as `confirm`.
                    await self.client.request("DELETE", f"/api/projects/{pid}", where="delete_project", json_body={"confirm": pid},
                                              headers={"X-Open-Science-Project": pid}, ok=(200, 202, 204, 404))
                except (MatchFailed, Unavailable) as exc:
                    log.warning("match project %s delete_project failed: %s", pid, exc)
                    continue
            else:
                self._stopped_shared = pid
            store.forget_project(name)
        return all_stopped

    async def _require_stopped(self, store: JobStore) -> None:
        if any(p["project_id"] and not p["runtime_stopped"] for p in store.pending_projects()):
            if not await self.cleanup_pending(store):
                raise MatchFailed("stop_runtime", "the previous matching runtime could not be stopped",
                                  "runtime_cleanup_pending")

    # -- phases

    async def _projects(self) -> list[dict]:
        rows = response_object(await self.client.request("GET", "/api/projects", where="find_project",
                                                        project_scoped=False), list)
        if not all(isinstance(p, dict) and isinstance(p.get("name"), str) for p in rows):
            raise Unavailable("matching platform returned invalid projects")
        return rows

    @staticmethod
    def _find_project(rows: list[dict], name: str) -> dict | None:
        return next((p for p in rows if p["name"] == name and not p.get("archivedAt")), None)

    async def _create_project(self, ctx: JobContext, name: str, *, isolated: bool) -> dict:
        for attempt in (1, 2):
            try:
                if isolated:
                    ctx.store.track_project(name, ctx.job_id)
                response = await self.client.request("POST", "/api/projects", where="create_project",
                                                     json_body={"name": name}, project_scoped=False)
                project = response_object(response)
                if isolated:
                    ctx.store.track_project(name, ctx.job_id, _response_id(project))
                return project
            except MatchFailed as exc:
                if not _is_project_limit(exc):
                    raise
                if attempt == 2:
                    raise MatchFailed("create_project", exc.message, "project_limit_exceeded") from None
                await self.cleanup_pending(ctx.store)

    async def _project(self, ctx: JobContext) -> str:
        await self._require_stopped(ctx.store)
        progress = ctx.job["progress"]
        isolated = progress.get("isolated_project", self.project_per_job)
        attempt = progress.get("attempt", 1)
        name = f"{PROJECT_NAME}-{ctx.patient}"
        rows = await self._projects()
        if isolated:
            shared = self._find_project(rows, PROJECT_NAME)
            if shared and (shared_id := _response_id(shared)) != self._stopped_shared:
                ctx.store.track_project(PROJECT_NAME, ctx.job_id, shared_id, delete_project=False)
                await self._require_stopped(ctx.store)
            name = f"superline-match-{ctx.job_id}" + (f"-{attempt}" if attempt > 1 else "")
        found = self._find_project(rows, name)
        if found is None:
            creating = asyncio.create_task(self._create_project(ctx, name, isolated=isolated))
            try:
                found = await asyncio.shield(creating)
            except asyncio.CancelledError:
                # Let an in-flight create settle before cleanup tries to find the project by name.
                await asyncio.gather(creating, return_exceptions=True)
                raise
        pid = _response_id(found)
        if isolated:
            ctx.store.track_project(name, ctx.job_id, pid)
        ctx.save(project_id=pid, phase="project",
                 progress={**progress, "attempt": attempt, "isolated_project": isolated, "project_owner": ctx.patient})
        return pid

    async def _session(self, ctx: JobContext, project_id: str) -> str:
        c = self.client
        for _ in range(60):
            try:
                r = await c.request("POST", "/api/runtime/sessions", where="create_session", json_body={}, headers={"X-Open-Science-Project": project_id})
                break
            except MatchFailed as e:
                if e.code not in ("runtime_limit_exceeded", "runtime_capacity_full", "plugin_apply_in_progress", "runtime_reserved_for_autopilot") and not e.retry:
                    raise
                await self.sleep(self.session_retry_s)
        else:
            raise MatchFailed("create_session", "the platform has no free runtime slot after 5 minutes", "runtime_limit_exceeded")
        sid = _response_id(response_object(r))
        ctx.save(session_id=sid, phase="session")
        response_object(await c.request("PUT", f"/api/research-sessions/{sid}", where="set_open_domain",
                                        json_body={"mode": "open-domain"}, headers={"X-Open-Science-Project": project_id}))
        return sid

    async def _plugin(self, ctx: JobContext, project_id: str, session_id: str) -> None:
        c = self.client
        waited, installed, warmed = 0.0, False, bool(ctx.job["progress"].get("warmup"))
        last = None
        while waited <= self.plugin_timeout_s:
            d = response_object(await c.request("GET", "/api/patient-matching", where="plugin_state", params={"projectId": project_id}))
            state = d.get("state")
            releases = d.get("releases", [])
            if not isinstance(state, str) or not isinstance(releases, list) or not all(isinstance(r, dict) for r in releases):
                raise Unavailable("matching platform returned invalid plugin status")
            if state != last:
                last = state
                ctx.save(progress={**ctx.job["progress"], "plugin_state": state})
            if state == "effective" and d.get("effective"):
                ctx.save(phase="plugin")
                return
            rel = releases[0].get("releaseId") if releases else None
            if not installed and state in ("disabled", "uninstalled", "rolled-back", "failed") and rel:
                response_object(await c.request("POST", "/api/patient-matching", where="plugin_install",
                                                params={"projectId": project_id},
                                                json_body={"action": "install", "releaseId": rel, "expectedRevision": d.get("revision")}))
                installed = True
            elif not warmed and waited >= min(60, self.plugin_timeout_s / 4) and state in ("waiting", None):
                # the plugin only takes effect after the first normal turn of an idle project
                attempt = ctx.job["progress"].get("attempt", 1)
                warmup_id = f"sl-{ctx.job_id}" + (f"-{attempt}" if attempt > 1 else "") + "-warm"
                await self._dispatch_text(ctx, session_id, warmup_id, "你好，请只回复“收到”。", save=False)
                ctx.save(progress={**ctx.job["progress"], "warmup": True})
                warmed = True
                await self._wait_session_idle(ctx, session_id)
            await self.sleep(self.plugin_step_s)
            waited += self.plugin_step_s
        raise MatchFailed("plugin_not_effective", f"patient-matching plugin still '{last}' after {int(self.plugin_timeout_s)} s", "plugin_not_effective")

    async def _wait_session_idle(self, ctx: JobContext, session_id: str) -> None:
        for _ in range(120):
            runs = await self._runs(session_id)
            if all(_is_terminal(r) for r in runs):
                return
            await self.sleep(min(5.0, self.poll_s))

    async def _dispatch_text(self, ctx, session_id: str, dispatch_id: str, text: str, save: bool = True) -> str:
        c = self.client
        for attempt in range(40):
            try:
                r = await c.request("POST", "/api/agent-runs/dispatch", where="dispatch",
                                    json_body={"sessionId": session_id, "dispatchId": dispatch_id, "text": text, "line": "answer"},
                                    )
                break
            except MatchFailed as e:
                if e.code == "agent_run_active" or e.retry:
                    await self.sleep(min(5.0, self.poll_s))
                    continue
                if e.code in ("credits_exhausted", "simulated_credits_exhausted"):
                    raise MatchFailed("dispatch", "the platform account has no credits left", e.code) from None
                raise
        else:
            raise MatchFailed("dispatch", "the session stayed busy", "agent_run_active")
        run_id = _response_id(response_object(r))
        if save:
            ctx.save(run_id=run_id, dispatch_id=dispatch_id, round=1, phase="dispatched")
        return run_id

    async def _dispatch(self, ctx: JobContext, session_id: str, attempt: int = 1) -> None:
        # dispatch ids are idempotent on the platform: a retry after a runtime restart needs a new one
        await self._dispatch_text(ctx, session_id, f"sl-{ctx.job_id}-{attempt}", dispatch_text(ctx.summary, ctx.trial))

    async def _observe(self, path, *, where, run_deadline=None, outage_deadline=None, **kwargs):
        """Retry a read of the submitted run, leaving its dispatch and runtime intact."""
        loop = asyncio.get_running_loop()
        delay = 2.0
        deadline = min(loop.time() + self.outage_timeout_s, run_deadline or float("inf"),
                       outage_deadline or float("inf"))
        try:
            async with asyncio.timeout_at(deadline):
                while True:
                    if loop.time() >= deadline:
                        raise TimeoutError
                    try:
                        return await self.client.request("GET", path, where=where, **kwargs)
                    except PlatformConnectionTimeout:
                        pass
                    except MatchFailed as exc:
                        if not exc.transient:
                            raise
                    await self.sleep(min(delay, max(0, deadline - loop.time())))
                    delay = min(30.0, delay * 2)
        except TimeoutError:
            if run_deadline is not None and loop.time() >= run_deadline:
                raise MatchFailed("follow_run", f"no end after {int(self.run_timeout_s)} s", "run_timeout") from None
            raise Unavailable("matching platform observation timed out") from None

    async def _runs(self, session_id: str, *, deadline=None) -> list[dict]:
        if deadline is None:
            response = await self.client.request("GET", "/api/agent-runs", where="poll_runs")
        else:
            response = await self._observe("/api/agent-runs", where="poll_runs", run_deadline=deadline)
        rows = response_object(response, (dict, list))
        if isinstance(rows, dict):
            rows = rows.get("runs", rows.get("items"))
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise Unavailable("matching platform returned an invalid run list")
        for row in rows:
            _response_id(row)
        return [r for r in rows if r.get("sessionId") in (session_id, None)]

    async def _follow(self, ctx: JobContext, session_id: str) -> None:
        """Wait for our run AND the automatic continuation rounds (`pm_…` dispatch ids) to end."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.run_timeout_s
        quiet = 0
        rounds = {ctx.job.get("run_id")}
        ctx.save(phase="following")
        while True:
            runs = await self._runs(session_id, deadline=deadline)
            mine = [r for r in runs if str(r.get("id")) == str(ctx.job["run_id"])]
            if not mine:                                      # not in the list: ask for the run itself
                try:
                    one = response_object(await self._observe(f"/api/runs/{ctx.job['run_id']}", where="poll_run",
                                                              run_deadline=deadline))
                    _response_id(one)
                    mine = [one]
                except MatchFailed as exc:
                    if exc.code == "run_timeout":
                        raise
            cont = [r for r in runs if str(_first(r, "dispatchId", default="")).startswith("pm_")]
            for r in cont:
                rounds.add(str(r.get("id")))
            tracked = mine + [r for r in cont if r not in mine]
            if not tracked:
                keys = sorted({k for r in runs for k in r})
                raise MatchFailed("follow_run", f"the dispatched run {ctx.job['run_id']} is not in the run list (fields seen: {keys})", "run_missing")
            statuses = {str(r.get("id")): _status(r) or ("ended" if _is_terminal(r) else "?") for r in tracked}
            ctx.save(progress={**ctx.job["progress"], "statuses": statuses, "polled_at": clock.real.iso(), "run_ids": sorted(rounds),
                               "run_keys": sorted(tracked[0])})
            active = [str(r.get("id")) for r in tracked if not _is_terminal(r)]
            bad = [r for r in mine if _is_bad(r)]
            if bad and not active and not [r for r in cont if _is_terminal(r) and not _is_bad(r)]:
                r = bad[0]
                if str(_first(r, "errorCode", default="")) == "runtime_session_error":
                    raise MatchFailed("follow_run", "the platform runtime session failed", "runtime_session_error")
                raise MatchFailed("follow_run", f"run ended as '{_status(r) or 'error'}' {_first(r, 'error', 'failureReason', default='')}".strip(), "run_" + (_status(r) or "error"))
            if active:
                quiet = 0
                await self._answer_questions(ctx, [r for r in tracked if str(r.get("id")) in active], deadline)
            else:
                quiet += 1
                ctx.save(round=max(ctx.job.get("round") or 1, len(rounds)))
                if quiet >= self.grace_polls:
                    return
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise MatchFailed("follow_run", f"no end after {int(self.run_timeout_s)} s", "run_timeout")
            await self.sleep(min(self.poll_s, remaining))

    async def _answer_questions(self, ctx: JobContext, runs: list[dict], deadline) -> None:
        """Run was told not to ask; if it asks anyway answer once per question with 'treat as missing'."""
        for r in runs:
            s = _status(r)
            if not any(w in s for w in ("question", "input", "waiting", "needs")):
                continue
            rid = str(r.get("id"))
            try:
                resp = await self._observe(f"/api/runs/{rid}/events", where="run_events", run_deadline=deadline,
                                           params={"since": ctx.job["progress"].get("event_since", 0)},
                                           headers={"Accept": "application/json"})
            except MatchFailed as exc:
                if exc.code == "run_timeout":
                    raise
                continue
            for m in re.finditer(r'"id"\s*:\s*"?([\w:-]+)"?[^{}]*?"type"\s*:\s*"question/requested"|"type"\s*:\s*"question/requested"[^{}]*?"id"\s*:\s*"?([\w:-]+)"?', resp.text):
                eid = m.group(1) or m.group(2)
                done = ctx.job["progress"].setdefault("answered", [])
                if eid in done:
                    continue
                await self.client.request("POST", f"/api/runs/{rid}/interactions/{eid}", where="answer_question",
                                          json_body={"decision": "answer", "answer": "信息只有这些，请按缺失处理"})
                done.append(eid)
                ctx.save(progress=ctx.job["progress"])

    async def _read(self, ctx: JobContext, session_id: str) -> dict:
        deadline = asyncio.get_running_loop().time() + self.outage_timeout_s
        ctx.save(phase="reading")
        artifact = ctx.job["progress"].get("artifact")
        if not artifact:
            try:
                tr = await self._observe(f"/api/runtime/sessions/{session_id}/transcript", where="read_transcript",
                                         outage_deadline=deadline)
                m = ARTIFACT_RE.findall(tr.text)
            except MatchFailed as e:
                raise MatchFailed("read_transcript", e.message, e.code) from None
            if not m:                                   # fall back to the run events of every round
                for rid in ctx.job["progress"].get("run_ids") or [ctx.job.get("run_id")]:
                    try:
                        ev = await self._observe(f"/api/runs/{rid}/events", where="read_events", outage_deadline=deadline,
                                                 headers={"Accept": "application/json"})
                    except MatchFailed:
                        continue
                    m = ARTIFACT_RE.findall(ev.text)
                    if m:
                        break
            if not m:
                raise MatchFailed("find_report", "no match_report artifact path in the session transcript or run events — the run ended without calling match_report", "report_missing")
            artifact = m[-1]
            ctx.save(progress={**ctx.job["progress"], "artifact": artifact})
        rep = await self._observe(artifact, where="read_report", outage_deadline=deadline)
        report = _json(rep)
        res = map_report(report, ctx.job["trial_id"], ctx.trial)
        if self.on_report:
            self.on_report(report)
        res["rounds"] = ctx.job.get("round") or 1
        res["report_artifact"] = artifact
        return res


class PlatformAdapter:
    """`MatchingAdapter` on the platform. Constructed without arguments by `integrations.base.get_matching()`."""

    def __init__(self, *, client: PlatformClient | None = None, store: JobStore | None = None, executor: PlatformExecutor | None = None, **executor_kw):
        self.client = client or PlatformClient(lambda: _creds_from_secret())
        self.executor = executor or PlatformExecutor(self.client, **executor_kw)
        self.service = MatchService(self.executor, store)

    async def start(self, patient_summary: str, trial: dict, *, patient: str) -> dict:
        return await self.service.start(patient_summary, trial, patient=patient)

    async def result(self, job_id: str) -> dict:
        return await self.service.result(job_id)

    async def resume(self) -> int:
        return await self.service.resume()

    async def aclose(self):
        await self.service.shutdown()
        if self.client is not None:
            await self.client.aclose()


def _creds_from_secret() -> dict:
    raw = CONFIG.secret("platform-account.json")
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        return {}


# ---------------------------------------------------------------- fake adapter

class FakeExecutor:
    """Deterministic, realistic result built from the trial's own checks evaluated on the patient's ledger facts."""

    def __init__(self, delay_s: float = 0.2):
        self.delay_s = delay_s

    async def execute(self, ctx: JobContext) -> dict:
        from . import trials_catalogue as cat
        ctx.save(phase="following")
        await asyncio.sleep(self.delay_s)
        trial = ctx.trial if ctx.trial.get("checks") is not None else cat.get(ctx.job["trial_id"])
        if trial is None:
            raise MatchFailed("fake", "unknown trial")
        r = cat.prescreen_one(trial, cat.patient_attributes(ctx.patient))
        rows = []
        for i, c in enumerate(r["checks"], 1):
            res = c["result"]
            verdict = {"met": "met", "not_met": "not_met"}.get(res, "uncertain")
            rows.append({"criterionId": f"criterion:{i}", "kind": c["kind"], "verdict": {"met": "satisfied", "not_met": "not-satisfied"}.get(res, "unknown"),
                         "basis": "stated" if res != "unknown" else "silent", "text": c["source"],
                         "reason": c["evidence_zh"] or "病历里没有这一项", "missingFact": c["needs_zh"]})
        elig = {"eligible": "eligible", "ineligible": "ineligible", "uncertain": "uncertain"}[r["status"]]
        report = {"rows": [{"trialId": trial["trial_id"], "clinicalEligibility": elig, "criteria": rows, "state": "complete",
                            "recommendation": {"priority": 0.5, "rationale": "初步结果"}}],
                  "openQuestions": [{"fact": n} for n in r["needs"]]}
        res = map_report(report, trial["trial_id"], trial)
        res["rounds"] = 1
        return res


class FakeAdapter(PlatformAdapter):
    def __init__(self, *, delay_s: float | None = None, store: JobStore | None = None):
        import os
        d = delay_s if delay_s is not None else float(os.environ.get("SUPERLINE_FAKE_MATCH_DELAY", "0.2"))
        self.client = None
        self.executor = FakeExecutor(d)
        self.service = MatchService(self.executor, store)
