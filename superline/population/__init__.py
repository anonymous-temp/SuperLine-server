"""Population interfaces shared by the ledger, forecast, operator API and matching."""
import asyncio
import logging
import time
from contextlib import suppress

from superline import clock, config, db
from . import state_file
from .detail import seed_details
from .generate import load_or_generate
from .prescreen import prescreen as run_prescreen
from .state import Population

log = logging.getLogger(__name__)
_state = None
_waiting_live = set()
_engine_enabled = False
_run_lock = None
_task = None
# After a full replay the first snapshot is written this soon, so the next start is fast even if this process dies.
FIRST_SNAPSHOT_AFTER_REPLAY_S = 30


def _audit(kind, **fields):
    from superline.appapi.audit import record

    record(kind, **fields)


def patient_beacons(patient):
    state = get_state()
    try:
        index = state.index(patient)
    except ValueError:
        return []
    with state.lock:
        return state.beacons(index)


def get_state():
    if _state is None:
        init()
    return _state


def init():
    global _state, _engine_enabled, _run_lock
    if _state is not None:
        return
    settings = config.CONFIG
    began = time.perf_counter()
    conn = db.connect(settings.db_path)
    baseline = settings.home / "population.npz"
    arrays = load_or_generate(baseline, settings.pop_n, settings.doc_n, settings.seed)
    seed_details(arrays, settings.detail_n, settings.seed, conn)
    store = None
    if settings.pop_snapshot:
        store = state_file.Store(settings.home / state_file.FILE, state_file.file_digest(baseline))
        store.clear_temporary()
    _state = Population(arrays, conn, settings.seed, snapshots=store)
    started = {**_state.restored, "seconds": round(time.perf_counter() - began, 3)}
    _audit("population_start", **started)
    if store is not None and started["path"] == "replay":
        log.warning("population: full replay (%s): %s rows in %.1f s", started["reason"], started["rows"],
                    started["seconds"])
    else:
        log.info("population: started %s", started)
    for patient in sorted(_waiting_live):
        mark_live(patient)
    _waiting_live.clear()
    _engine_enabled = settings.engine
    _run_lock = asyncio.Lock()
    from superline.app import register_shutdown, register_startup

    clock.on_advance(_advance, key="population.engine")
    register_startup(_run)
    register_shutdown(_shutdown)


async def _shutdown():
    global _state
    clock.off_advance("population.engine")
    try:
        if _task is not None:
            _task.cancel()
            with suppress(asyncio.CancelledError):
                await _task
    finally:
        if _state is not None:
            await save_snapshot(_state, "shutdown")
            _state.close()
            _state = None


async def save_snapshot(state, reason):
    """Copy the state under its lock, write the file off the event loop, and audit the outcome. Never raises."""
    if state.snapshots is None:
        return None
    began = time.perf_counter()
    try:
        taken = state.take_snapshot()
        if taken is None:
            _audit("population_snapshot", reason=reason, outcome="unchanged")
            return "unchanged"
        result = await asyncio.to_thread(state.snapshots.write, taken)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.exception("population snapshot failed (%s)", reason)
        _audit("population_snapshot", reason=reason, outcome="failed", error=f"{type(exc).__name__}: {exc}")
        return "failed"
    if result["outcome"] == "written":
        state.snapshot_written(taken)
    _audit("population_snapshot", reason=reason, **result, seconds=round(time.perf_counter() - began, 3),
           copy_ms=taken.taken_ms, covered_rowid=taken.meta["covered"], columns=len(taken.columns),
           dirty=len(taken.meta["dirty"]))
    return result["outcome"]


async def _snapshots(state, hours):
    interval = hours * 3600
    await asyncio.sleep(FIRST_SNAPSHOT_AFTER_REPLAY_S if state.restored["path"] == "replay" else interval)
    while True:
        await save_snapshot(state, "periodic")
        await asyncio.sleep(interval)


async def _run():
    global _task
    state = get_state()

    async def stream():
        while True:
            state.stream.flush(paced=True)
            await asyncio.sleep(.05)

    async def engine():
        while True:
            await asyncio.sleep(.1)
            async with _run_lock:
                await _span(state, state.engine.cursor, clock.now())

    _task = asyncio.current_task()
    try:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(stream())
            if _engine_enabled:
                tasks.create_task(engine())
            if state.snapshots is not None and config.CONFIG.pop_snapshot_hours > 0:
                tasks.create_task(_snapshots(state, config.CONFIG.pop_snapshot_hours))
    finally:
        _task = None


async def _span(state, start, end):
    if end <= start:
        return
    for _ in state.engine.batches(start, end):
        await asyncio.sleep(0)
    state.engine.cursor = end


async def _advance(old, new):
    if _state is None or not _engine_enabled:
        return
    state = _state
    async with _run_lock:
        # Let the operator request acknowledge the jump before processing any events.
        await asyncio.sleep(0)
        start = state.engine.cursor
        if new <= start:
            return
        if start < old:
            await _span(state, start, old)
        start = max(start, old)
        state.stream.seal()
        state.stream.deferred = True
        try:
            for frame in range(1, 31):
                await _span(state, state.engine.cursor, start + (new - start) * frame / 30)
                state.stream.seal()
        finally:
            state.stream.deferred = False


def state_of(patient):
    state = get_state()
    with state.lock:
        return state.state_of(patient)


def apply_external(event):
    return get_state().apply_external(event)


def mark_live(patient):
    if _state is None:
        _waiting_live.add(patient)
    else:
        _state.mark_live(patient)


def prescreen(criteria):
    state = get_state()
    with state.lock:
        return run_prescreen(state, criteria)


def detail_patient_ids():
    return list(get_state().detail_patient_ids)


def count_relevant(criteria):
    return prescreen(criteria)["eligible"]


def snapshot():
    return get_state().snapshot()


def routes():
    from .api import routes as operator_routes

    return operator_routes()
