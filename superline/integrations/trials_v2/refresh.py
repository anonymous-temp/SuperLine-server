"""Daily registry refresh and background cache maintenance."""
import asyncio
from collections import Counter
from contextlib import contextmanager
from datetime import date, timedelta
import fcntl
import logging
import os
from pathlib import Path

import httpx

from ... import clock, ids
from ...config import CONFIG
from . import Store, catalogue, screening
from .sources import CT_URL, EVIMED_URL, RegistryClient

log = logging.getLogger(__name__)


def daily_slot(now, hour):
    return (now - timedelta(hours=hour)).date()


def refresh_hour():
    hour = int(os.environ.get("SUPERLINE_TRIALS_REFRESH_HOUR", "3"))
    if not 0 <= hour <= 6:
        raise ValueError("SUPERLINE_TRIALS_REFRESH_HOUR must be between 0 and 6")
    return hour


def enabled():
    return os.environ.get("SUPERLINE_TRIALS_REFRESH", "1" if CONFIG.matching == "platform" else "0") == "1"


@contextmanager
def maintenance_lock():
    """Serialize the scheduler and operator commands across processes on the same home."""
    path = CONFIG.home / "trial-v2.lock"
    with path.open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def _read_key(path):
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


async def run(store, *, registry=None, model=None, operation="refresh", slot=None, scope="all", facts=None):
    """Run one maintenance operation under the caller's exclusive maintenance lock."""
    facts = screening.facts_for(ids.ZHOU) if facts is None else facts
    stamp = clock.real.now()
    run_id = store.start_run(clock.real.iso(stamp), operation, slot)
    report = {"added": 0, "updated": 0, "translated": 0, "assessed": 0, "failed": 0, "errors": {},
              "model_calls": {}, "model_tokens": {}, "sources": {}, "facts_hash": screening.digest(facts)}
    errors = Counter()
    try:
        if registry is not None:
            known = {row["trial_id"] for row in store.rows()}
            watermark = store.watermark()
            # Re-read the previous calendar day across the registry and Shanghai time zones.
            since = (date.fromisoformat(watermark) - timedelta(days=1)).isoformat() if watermark else None
            ct, ct_errors = await registry.ct_updates(since, known)
            evimed, ev_errors = await registry.evimed_updates(known)
            extra, detail_errors = await registry.ct_details(sorted(
                tid for tid in evimed if tid.startswith("NCT") and tid not in known and tid not in ct))
            ct.update((row["trial_id"], row) for row in extra)
            status = report["sources"]
            for source, failures, records in (("ctgov", ct_errors + detail_errors, ct), ("evimed", ev_errors, evimed)):
                state = ("succeeded" if not failures else "not_configured"
                         if all(key.endswith(":missing_key") for key in failures) else "failed")
                status[source] = {"status": state, "records": len(records), "errors": dict(failures)}
                errors.update(failures)
            supported = [row for tid, row in evimed.items() if tid.startswith("ChiCTR") or tid in ct or tid in known]
            report["added"], report["updated"] = store.upsert(
                [*ct.values(), *supported], watermark=stamp.date().isoformat() if not ct_errors else None)
        if model is not None:
            tasks = {"translate": ("title",), "assess": ("screen",), "facts": ("screen",)}.get(operation, ("title", "screen"))
            result = await screening.enrich(store, model, scope=scope, tasks=tasks, facts=facts)
            errors.update(result.pop("errors"))
            report.update(result)
    except asyncio.CancelledError:
        errors["interrupted"] += 1
        raise
    except Exception:
        errors["internal"] += 1
        raise
    finally:
        report.update(failed=sum(errors.values()), errors=dict(errors))
        store.finish_run(run_id, clock.real.iso(), report)
        log.info("trial catalogue %s: added=%s updated=%s translated=%s assessed=%s failed=%s",
                 operation, *(report[k] for k in ("added", "updated", "translated", "assessed", "failed")))
    return report


async def execute(operation, *, hour=None, scope="all", facts=None, path=None):
    """Entry point shared by the server loop and maintenance CLI."""
    CONFIG.home.mkdir(parents=True, exist_ok=True)
    with maintenance_lock() as locked:
        if not locked:
            return {"skipped": "maintenance_in_progress"}
        if operation == "import":
            store = Store()
            added, updated = store.import_seed(once=True)
            if path:
                extra_added, extra_updated = store.import_seed(path)
                added += extra_added
                updated += extra_updated
            return {"added": added, "updated": updated, "total": len(store.rows())}
        store = catalogue()
        slot = None
        if hour is not None:
            slot = daily_slot(clock.real.now(), hour).isoformat()
            if slot <= (store.last_daily_slot() or ""):
                return {"skipped": "daily_slot_complete"}
        async with httpx.AsyncClient(timeout=httpx.Timeout(75, connect=10), trust_env=False) as http:
            model = screening.Model(http, _read_key(CONFIG.secrets_dir / "deepseek.key"))
            registry = None
            if operation == "refresh":
                key_path = Path(os.environ.get("SUPERLINE_TRIALS_EVIMED_KEY_FILE", CONFIG.secrets_dir / "evimed.key"))
                registry = RegistryClient(http, _read_key(key_path),
                                          ct_url=os.environ.get("SUPERLINE_TRIALS_CT_URL", CT_URL),
                                          evimed_url=os.environ.get("SUPERLINE_TRIALS_EVIMED_URL", EVIMED_URL))
            return await run(store, registry=registry, model=model, operation=operation, slot=slot, scope=scope, facts=facts)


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
                facts = screening.facts_for(ids.ZHOU)
                current = screening.digest(facts)
                if previous is None:
                    previous = next((entry["result"]["facts_hash"] for entry in catalogue().status()
                                     if entry["result"] and entry["operation"] in ("facts", "refresh")
                                     and "facts_hash" in entry["result"]), None)
                if current != previous:
                    changed = await execute("facts", facts=facts)
                    if "facts_hash" in changed:
                        previous = changed["facts_hash"]
        except Exception as exc:
            log.error("trial catalogue maintenance failed: %s", type(exc).__name__)
        await asyncio.sleep(60)
