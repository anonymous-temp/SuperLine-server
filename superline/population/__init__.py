"""Population interfaces shared by the ledger, forecast, operator API and matching."""
import asyncio
from contextlib import suppress

from superline import clock, config, db
from .detail import seed_details
from .generate import load_or_generate
from .prescreen import prescreen as run_prescreen
from .state import Population

_state = None
_waiting_live = set()
_engine_enabled = False
_run_lock = None
_task = None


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
    conn = db.connect(settings.db_path)
    arrays = load_or_generate(settings.home / "population.npz", settings.pop_n, settings.doc_n, settings.seed)
    seed_details(arrays, settings.detail_n, settings.seed, conn)
    _state = Population(arrays, conn, settings.seed)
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
            _state.close()
            _state = None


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
    conn = get_state().conn
    return [row[0] for row in conn.execute(
        "SELECT DISTINCT patient FROM facts WHERE source_kind='sim' AND source_ref='population.detail' ORDER BY patient")]


def count_relevant(criteria):
    return prescreen(criteria)["eligible"]


def snapshot():
    return get_state().snapshot()


def routes():
    from .api import routes as operator_routes

    return operator_routes()
