"""Daily registry refresh and background cache maintenance."""
import asyncio
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, contextmanager, nullcontext
from datetime import date, timedelta
import fcntl
from itertools import batched
import logging
import os
from pathlib import Path

import httpx

from ... import clock
from ...config import CONFIG
from . import Store, catalogue, screening
from .diagnostics import Errors
from .sources import Budget, CT_URL, EVIMED_URL, RegistryClient

log = logging.getLogger(__name__)
TRANSLATE, MANUAL, BACKGROUND = range(3)
LOCK_RETRY_S = 0.1


def daily_slot(now, hour):
    return (now - timedelta(hours=hour)).date()


def refresh_hour():
    hour = int(os.environ.get("SUPERLINE_TRIALS_REFRESH_HOUR", "3"))
    if not 0 <= hour <= 6:
        raise ValueError("SUPERLINE_TRIALS_REFRESH_HOUR must be between 0 and 6")
    return hour


def enabled():
    return os.environ.get("SUPERLINE_TRIALS_REFRESH", "1" if CONFIG.matching == "platform" else "0") == "1"


def _try_lock(file, mode=fcntl.LOCK_EX):
    try:
        fcntl.flock(file, mode | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _lock_file(suffix=""):
    return (CONFIG.home / f"trial-v2{suffix}.lock").open("a", encoding="utf-8")


@contextmanager
def maintenance_lock():
    """Probe the same cross-process lease used for catalogue writes and model batches."""
    with _lock_file() as lock:
        yield _try_lock(lock)


@asynccontextmanager
async def _priority_ticket(priority):
    with _lock_file(f"-wait-{priority}") as ticket:
        while not _try_lock(ticket, fcntl.LOCK_SH):
            await asyncio.sleep(LOCK_RETRY_S)
        yield


@asynccontextmanager
async def _batch_lock(priority):
    """Yield the data lock to a waiting translation or operator at a batch boundary."""
    with _lock_file() as lock:
        async with _priority_ticket(priority):
            while True:
                with ExitStack() as probes:
                    # Hold the probes until admission so a higher-priority waiter cannot slip in.
                    higher = (probes.enter_context(_lock_file(f"-wait-{rank}")) for rank in range(priority))
                    if all(_try_lock(file) for file in higher) and _try_lock(lock):
                        break
                await asyncio.sleep(LOCK_RETRY_S)
        yield
    await asyncio.sleep(0)


@asynccontextmanager
async def _refresh_lock():
    """Share one registry refresh across processes without blocking translation or assessment."""
    with _lock_file("-refresh") as lock:
        while not _try_lock(lock):
            await asyncio.sleep(LOCK_RETRY_S)
        yield


@asynccontextmanager
async def _run_lifetime(store):
    with _lock_file("-runs") as active:
        with _lock_file("-runs-admission") as admission:
            while not _try_lock(admission):
                await asyncio.sleep(LOCK_RETRY_S)
            # Only the first concurrent operation can account for runs left by a previous process.
            if _try_lock(active):
                store.finish_abandoned_runs(clock.real.iso())
            fcntl.flock(active, fcntl.LOCK_SH)
        yield


def _read_key(path):
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


async def run(store, *, registry=None, model=None, operation="refresh", slot=None, scope="all", facts=None,
              priority=None, budget=None, patients=None):
    """Fetch registry data and enrich its cache in independently admitted batches.

    Screening runs once per target patient (`patients`, default: every patient with a device). `facts` maps a
    patient id to an explicit fact list that replaces his ledger read (maintenance CLI and tests)."""
    targets = sorted(patients if patients is not None else screening.patients()) if operation != "translate" else []
    if isinstance(facts, list) and facts:
        if patients is None or len(targets) != 1:
            raise ValueError("An explicit fact list requires one named patient")
        facts = {targets[0]: facts}
    given = facts or {}
    if not isinstance(given, dict) or any(k not in targets or not isinstance(v, list) for k, v in given.items()):
        raise ValueError("Screening facts must map target patients to fact lists")
    facts_by = {patient: given[patient] if patient in given else screening.facts_for(patient) for patient in targets}
    facts_hash = screening.facts_digest(targets, facts_by)

    def lock_for(task):
        if priority is None:
            return nullcontext()
        return _batch_lock(TRANSLATE if task == "title" else priority)


    stamp = clock.real.now()
    begin_registry = getattr(registry, "begin", None)
    checkpoint = store.refresh_checkpoint() if begin_registry is not None else {}
    if registry is not None and budget is None:
        budget = Budget()
    if begin_registry is not None:
        begin_registry(budget, checkpoint)
    # A resumed pass completes the original slot and date range, even across midnight.
    target = checkpoint.setdefault("target", stamp.date().isoformat())
    effective_slot = checkpoint.setdefault("slot", slot)
    run_id = store.start_run(clock.real.iso(stamp), operation, effective_slot)
    report = {"added": 0, "updated": 0, "translated": 0, "assessed": 0, "failed": 0, "errors": {},
              "model_calls": {}, "model_tokens": {}, "sources": {}, "facts_hash": facts_hash}
    errors = Errors()
    try:
        if registry is not None:
            known = {row["trial_id"] for row in store.rows()}
            watermark = store.watermark()
            # Re-read the previous calendar day across the registry and Shanghai time zones.
            since = (date.fromisoformat(watermark) - timedelta(days=1)).isoformat() if watermark else None
            since = checkpoint.setdefault("since", since)
            ct, ct_errors = await registry.ct_updates(since, known)
            evimed, ev_errors = await registry.evimed_updates(known)
            if begin_registry is not None and registry.deferred:
                extra, detail_errors = [], Errors()
            else:
                # Preserve batch boundaries even when detail rows were already committed.
                detail_ids = checkpoint.setdefault("detail_ids", sorted(
                    tid for tid in evimed if tid.startswith("NCT") and tid not in known and tid not in ct))
                extra, detail_errors = await registry.ct_details(detail_ids)
            ct.update((row["trial_id"], row) for row in extra)
            ct_failures = Errors()
            ct_failures.absorb(ct_errors)
            ct_failures.absorb(detail_errors)
            for source, failures, records in (("ctgov", ct_failures, ct), ("evimed", ev_errors, evimed)):
                if not failures:
                    state = "succeeded"
                elif all(key.endswith(":missing_key") for key in failures):
                    state = "not_configured"
                else:
                    state = "partial" if records or getattr(failures, "successes", 0) else "failed"
                report["sources"][source] = {"status": state, "records": len(records), "errors": dict(failures)}
                errors.absorb(failures)
            supported = [row for tid, row in evimed.items() if tid.startswith("ChiCTR") or tid in ct or tid in known]
            # Keep the ClinicalTrials.gov/EviMed rows together for each trial as they are merged.
            by_trial = {}
            for row in [*ct.values(), *supported]:
                by_trial.setdefault(row["trial_id"], []).append(row)
            for batch in batched(by_trial.values(), 100):
                async with lock_for("registry"):
                    added, updated = store.upsert([row for rows in batch for row in rows])
                    report["added"] += added
                    report["updated"] += updated
            if not ct_errors:
                async with lock_for("registry"):
                    store.upsert([], watermark=target)
            if begin_registry is not None and registry.deferred:
                store.save_refresh_checkpoint(checkpoint)
        if model is not None:
            tasks = {"translate": ("title",), "assess": ("screen",), "facts": ("screen",)}.get(operation, ("title", "screen"))
            translation_priority = nullcontext() if priority is None else _priority_ticket(TRANSLATE)
            model_progress = checkpoint.setdefault("model", {}) if begin_registry is not None and not registry.deferred else None
            # Translation is shared by every patient; screening is per patient, each with its own resumable progress.
            passes = [(None, tuple(task for task in tasks if task == "title"))] + [
                (patient, ("screen",)) for patient in targets if facts_by[patient] and "screen" in tasks]
            exhausted = False
            for patient, pass_tasks in passes:
                if not pass_tasks:
                    continue
                progress = None if model_progress is None else model_progress.setdefault(patient or "-", {})
                result = await screening.enrich(store, model, scope=scope, tasks=pass_tasks, patient=patient,
                                                facts=facts_by.get(patient), lock_for=lock_for,
                                                still_current=lambda: patient is None or patient in given or
                                                screening.facts_for(patient) == facts_by[patient], translation_priority=translation_priority,
                                                budget=budget, progress=progress)
                details = {key: result.pop(key) for key in ("errors", "error_counts", "error_samples", "retry_pending")}
                errors.absorb(Errors(details))
                for key in ("translated", "assessed"):
                    report[key] += result.pop(key, 0)
                report.update(result)
                if result.get("budget_exhausted"):
                    exhausted = True
                    break
            if not exhausted:
                checkpoint.pop("model", None)
        if begin_registry is not None:
            deferred = registry.deferred or report.get("budget_exhausted", False)
            # Honor server cooldowns even when the previous pass used its last attempt.
            pace = {key: checkpoint[key] for key in ("ctgov_pace", "evimed_pace")
                    if key in checkpoint and checkpoint[key]["ready"] > budget.wall()}
            if deferred:
                store.save_refresh_checkpoint(checkpoint)
                report["budget_exhausted"] = True
            else:
                store.save_refresh_checkpoint({**pace, "plan": checkpoint["plan"]} if pace else {})
    except asyncio.CancelledError:
        errors.record("interrupted", kind="interrupted")
        raise
    except Exception:
        errors.record("internal", kind="internal")
        raise
    finally:
        report.update(failed=sum(errors.values()), **errors.report())
        store.finish_run(run_id, clock.real.iso(), report)
        log.info("trial catalogue %s: added=%s updated=%s translated=%s assessed=%s failed=%s",
                 operation, *(report[k] for k in ("added", "updated", "translated", "assessed", "failed")))
    return report


async def execute(operation, *, hour=None, scope="all", facts=None, path=None):
    """Entry point shared by the server loop and maintenance CLI."""
    CONFIG.home.mkdir(parents=True, exist_ok=True)
    if operation == "import":
        async with _batch_lock(MANUAL):
            store = Store()
            added, updated = store.import_seed(once=True)
            if path:
                extra_added, extra_updated = store.import_seed(path)
                added += extra_added
                updated += extra_updated
            return {"added": added, "updated": updated, "total": len(store.rows())}
    async with AsyncExitStack() as lifetime:
        if operation == "refresh":
            await lifetime.enter_async_context(_refresh_lock())
        store = catalogue()
        slot = None
        if hour is not None:
            slot = daily_slot(clock.real.now(), hour).isoformat()
            if slot <= (store.last_daily_slot() or ""):
                return {"skipped": "daily_slot_complete"}
        await lifetime.enter_async_context(_run_lifetime(store))
        http = await lifetime.enter_async_context(httpx.AsyncClient(timeout=httpx.Timeout(75, connect=10), trust_env=False))
        model = screening.Model(http, _read_key(CONFIG.secrets_dir / "deepseek.key"))
        registry = None
        if operation == "refresh":
            key_path = Path(os.environ.get("SUPERLINE_TRIALS_EVIMED_KEY_FILE", CONFIG.secrets_dir / "evimed.key"))
            registry = RegistryClient(http, _read_key(key_path),
                                      ct_url=os.environ.get("SUPERLINE_TRIALS_CT_URL", CT_URL),
                                      evimed_url=os.environ.get("SUPERLINE_TRIALS_EVIMED_URL", EVIMED_URL))
        priority = BACKGROUND if hour is not None or operation == "facts" else MANUAL
        return await run(store, registry=registry, model=model, operation=operation, slot=slot,
                         scope=scope, facts=facts, priority=priority)


async def loop():
    """Run once per Shanghai wall-clock slot and refresh stale screens after ledger changes."""
    if not enabled():
        return
    hour = refresh_hour()
    previous = None
    while True:
        try:
            report = await execute("refresh", hour=hour)
            if report.get("facts_hash"):
                previous = report["facts_hash"]
            elif report.get("skipped") == "daily_slot_complete":
                current = screening.facts_digest(screening.patients())
                if previous is None:
                    previous = next((entry["result"]["facts_hash"] for entry in catalogue().status()
                                     if entry["result"] and entry["operation"] in ("facts", "refresh")
                                     and "facts_hash" in entry["result"]), None)
                if current != previous:
                    changed = await execute("facts")
                    if "facts_hash" in changed:
                        previous = changed["facts_hash"]
        except Exception as exc:
            log.error("trial catalogue maintenance failed: %s", type(exc).__name__)
        await asyncio.sleep(60)
