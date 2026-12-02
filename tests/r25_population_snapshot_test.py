"""The population state file: a start from it plus the transitions after it equals a full replay of the table."""
import json
import sqlite3
import threading
import time
from datetime import timedelta

import numpy as np
import pytest

from superline import bus, clock, config, db, ids, population, purge
from superline.population import state_file
from superline.population.generate import generate
from superline.population.state import Population

N, DOCTORS, SEED = 2000, 1500, 20261118


@pytest.fixture
def world(tmp_path, monkeypatch):
    clock.init("2026-11-18T08:00:00+08:00")
    bus.reset()
    opened = []

    class World:
        conn = db.connect(tmp_path / "pop.db")
        store = state_file.Store(tmp_path / state_file.FILE, "baseline-1")
        path = tmp_path

        def start(self, conn=None, store=None, n=N):
            state = Population(generate(n, DOCTORS, SEED), conn or self.conn, SEED, snapshots=store)
            opened.append(state)
            monkeypatch.setattr(population, "_state", state)
            return state

        def copy_db(self, name):
            target = sqlite3.connect(tmp_path / name)
            self.conn.backup(target)
            target.close()
            return db.connect(tmp_path / name)

        def write(self, state):
            taken = state.take_snapshot()
            assert self.store.write(taken)["outcome"] == "written"
            state.snapshot_written(taken)
            return taken

    yield World()
    for state in opened:
        state.close()
    bus.reset()


def image(state):
    """Everything a start restores, plus what is derived from it."""
    return {
        "arrays": {name: column.copy() for name, column in state.arrays.items()},
        # A None entry and a missing one read the same everywhere (`.get`, `state_of` drops None).
        "observed": {key: value for key, value in state._observed.items() if value is not None},
        "text": {key: value for key, value in state._text.items() if value is not None},
        "counts": state.counters.counts(), "levels": list(state.counters.levels),
        "fields": dict(state.counters.fields), "groups": list(state.group_counts),
        "current": {key: dict(value) for key, value in state.counters.current.items()},
        "layout": {key: value.tolist() for key, value in state.layout_counts.items()},
        "beacons": state.beacons(), "states": [state.state_of(ids.patient(i)) for i in (43, 201, 1990)],
    }


def assert_same(left, right):
    assert left["arrays"].keys() == right["arrays"].keys()
    for name, column in left["arrays"].items():
        other = right["arrays"][name]
        assert column.dtype == other.dtype and column.shape == other.shape, name
        assert np.array_equal(column, other, equal_nan=True), name
    for key in left:
        if key != "arrays":
            assert left[key] == right[key], key


def external(patient, point, value, **data):
    return {"kind": "patient.checkin", "actor": {"type": "patient", "id": patient}, "source": "app",
            "data": {"point": point, "value": value, **data}, "text": "提交记录"}


def run_engine(state, days):
    start = state.engine.cursor
    with state.transaction():
        pass
    for _ in state.engine.batches(start, start + timedelta(days=days)):
        pass
    state.engine.cursor = start + timedelta(days=days)


def course_patient(state):
    """A simulated member of a course disease whose marker is journaled (so its column is stored) and drifts."""
    return next(i for i in np.flatnonzero(state.arrays["template"] == 255) if not state.arrays["live"][i])


def busy(conn, count, *, skip=("P000043", "P000201")):
    """Simulated patients with the most transitions, so a purge really deletes rows."""
    rows = conn.execute("SELECT patient FROM transitions GROUP BY patient ORDER BY count(*) DESC, patient LIMIT ?",
                        (count + len(skip),))
    return [patient for (patient,) in rows if patient not in skip][:count]


def purge_patient(conn, patient):
    with db.tx(conn):
        purge.purge(conn, patient)


def test_snapshot_plus_tail_equals_full_replay(world):
    live = world.start(store=world.store)
    assert live.restored["path"] == "replay" and live.restored["reason"] == "no snapshot file"

    # Phase 1: a week of engine (a weekly step drifts the course markers), app events, purges and a rollback.
    population.mark_live("P000201")
    for record in (external("P000043", "x_note", "夜里起来两次"), external("P000043", "x_leak_g", 1),
                   external("P000043", "point_141", ["糖尿病"], observed_at="2026-11-20"),
                   external("P000201", "x_glucose", 8.4)):
        population.apply_external(record)
    run_engine(live, 8)
    marker = live.arrays["x_cea"]
    i = course_patient(live)
    with live.transaction():
        live._assign(i, {"id": bus.reserve_id(), "sim_time": clock.iso()}, "x_cea", 12.5)
    assert not np.array_equal(marker, live._journaled["x_cea"], equal_nan=True), "the weekly drift was not exercised"
    reseeded, deleted, later = busy(live.conn, 3)
    changes = live.conn.execute("SELECT field, old FROM transitions WHERE patient=? ORDER BY rowid DESC",
                                (reseeded,)).fetchall()
    assert changes and live.conn.execute("SELECT 1 FROM transitions WHERE patient=?", (deleted,)).fetchone()
    with live.lock:
        purge_patient(live.conn, reseeded)
        live.restore_patient(reseeded, changes)
    purge_patient(live.conn, deleted)  # Account deletion: the rows go, the live row is left as it was.
    rolled = 300
    with pytest.raises(RuntimeError), live.transaction():
        live.event(rolled, "patient.checkin", {"point": "x_pads", "value": 3})
        raise RuntimeError("abandon")
    taken = world.write(live)
    assert {reseeded, deleted, ids.patient(rolled + 1)} <= set(taken.meta["dirty"])
    assert np.array_equal(taken.columns["x_cea"], live._journaled["x_cea"], equal_nan=True)
    assert {"x_cea", "ever:point_141", "point_141", "level"} <= set(taken.columns)

    # Phase 2: the tail. More engine and app events, a new row for the deleted patient, and a purge after the file.
    run_engine(live, 6)
    population.apply_external(external("P000043", "x_note", "今天好多了"))
    with live.transaction():
        live._assign(ids.patient_num(deleted) - 1, {"id": bus.reserve_id(), "sim_time": clock.iso()}, "visit_due",
                     740000)
    purge_patient(live.conn, later)
    live.close()

    replayed = world.start(conn=world.copy_db("replayed.db"))
    loaded = world.start(store=world.store)
    assert replayed.restored["path"] == "replay"
    assert loaded.restored["path"] == "snapshot", loaded.restored
    assert loaded.restored["tail_rows"] > 0 and loaded.restored["dirty"] >= 4
    assert loaded.restored["covered_rowid"] == taken.meta["covered"]
    assert loaded._text and loaded._observed
    assert_same(image(replayed), image(loaded))


def test_unusable_files_fall_back_to_a_full_replay(world, monkeypatch):
    first = world.start(store=world.store)
    run_engine(first, 2)
    world.write(first)
    first.close()

    other = state_file.Store(world.store.path, "baseline-2")
    assert world.start(store=other).restored["reason"] == "stamp differs (baseline)"
    bigger = world.start(store=world.store, n=N + 100).restored
    assert bigger["path"] == "replay" and bigger["reason"].startswith("stamp differs (arrays")
    monkeypatch.setattr(state_file, "FORMAT", state_file.FORMAT + 1)
    assert world.start(store=world.store).restored["reason"].startswith("format")
    monkeypatch.undo()

    good = world.store.path.read_bytes()
    world.store.path.write_bytes(good[: len(good) // 2])
    assert world.start(store=world.store).restored["reason"].startswith("unreadable")
    world.store.path.write_bytes(good)
    with np.load(world.store.path, allow_pickle=False) as npz:
        members = {name: npz[name] for name in npz.files}
    meta = json.loads(members["meta"].tobytes())
    del meta["dirty"]
    members["meta"] = np.frombuffer(json.dumps(meta).encode(), dtype=np.uint8)
    with open(world.store.path, "wb") as handle:
        np.savez(handle, **members)
    assert world.start(store=world.store).restored["reason"].startswith("unusable (KeyError")
    world.store.path.write_bytes(good)
    assert world.start(store=world.store).restored["path"] == "snapshot"

    fresh = db.connect(world.path / "fresh.db")
    assert world.start(conn=fresh, store=world.store).restored["reason"] == "written for another database"


def test_a_snapshot_newer_than_the_database_is_not_used(world):
    live = world.start(store=world.store)
    run_engine(live, 2)
    restored_db = world.copy_db("backup.db")  # A backup taken before the snapshot.
    run_engine(live, 2)
    world.write(live)
    live.close()
    fallback = world.start(conn=restored_db, store=world.store)
    assert fallback.restored["path"] == "replay" and "table ends at" in fallback.restored["reason"]
    assert_same(image(fallback), image(world.start(conn=restored_db)))


def test_reused_rowids_retire_the_snapshot(world):
    live = world.start(store=world.store)
    run_engine(live, 2)
    taken = world.write(live)
    top = taken.meta["anchor"][1]  # The latest writer: purging him frees the top rowids for reuse.
    purge_patient(live.conn, top)
    run_engine(live, 1)
    live.close()
    restored = world.start(store=world.store).restored
    assert restored["path"] == "replay" and "changed" in restored["reason"]


def test_purge_log_is_pruned_and_a_file_older_than_the_pruning_is_not_used(world):
    live = world.start(store=world.store)
    run_engine(live, 2)
    world.write(live)
    old = world.store.path.read_bytes()
    purge_patient(live.conn, busy(live.conn, 1)[0])  # After the file: the next start rebuilds him from the purge log.
    live.close()

    again = world.start(store=world.store)  # Its start sequence is past the purge, so its file prunes that row.
    assert again.restored["path"] == "snapshot" and again.restored["dirty"] == 1
    assert world.conn.execute("SELECT count(*) FROM population_purges").fetchone()[0] == 1
    run_engine(again, 1)
    world.write(again)
    assert world.conn.execute("SELECT count(*) FROM population_purges").fetchone()[0] == 0
    again.close()
    world.store.path.write_bytes(old)  # The purge it relied on is no longer in the log.
    assert world.start(store=world.store).restored["reason"] == "purge log was pruned past the snapshot"


def test_snapshot_taken_while_the_engine_writes_matches_its_covered_rowid(world):
    live = world.start(store=world.store)
    takens, errors = [], []

    def drive():
        try:
            run_engine(live, 4)
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    worker = threading.Thread(target=drive)
    worker.start()
    while worker.is_alive():
        taken = live.take_snapshot()
        if taken is not None:
            live.snapshot_written(taken)
            takens.append(taken)
        time.sleep(.02)
    worker.join()
    assert not errors
    covered = sorted({taken.meta["covered"] for taken in takens})
    top = world.conn.execute("SELECT max(rowid) FROM transitions").fetchone()[0]
    middle = [taken for taken in takens if 0 < taken.meta["covered"] < top]
    assert len(covered) >= 3 and middle
    for taken in middle[:: max(1, len(middle) // 3)][:3]:
        copy = world.copy_db(f"at-{taken.meta['covered']}.db")
        copy.execute("DELETE FROM transitions WHERE rowid > ?", (taken.meta["covered"],))
        reference = world.start(conn=copy)
        for name, column in taken.columns.items():
            expected = reference._journaled.get(name, reference.arrays[name])
            assert np.array_equal(column, expected, equal_nan=True), (taken.meta["covered"], name)
        stored = {(i, key): value for i, key, value in json.loads(taken.observed)}
        assert stored == reference._observed


@pytest.mark.asyncio
async def test_periodic_write_is_skipped_when_nothing_changed(world):
    live = world.start(store=world.store)
    run_engine(live, 1)
    assert await population.save_snapshot(live, "periodic") == "written"
    before = world.store.path.stat().st_mtime_ns, world.store.path.read_bytes()
    assert await population.save_snapshot(live, "periodic") == "unchanged"
    assert (world.store.path.stat().st_mtime_ns, world.store.path.read_bytes()) == before
    population.apply_external(external("P000043", "x_note", "新的一条"))
    assert await population.save_snapshot(live, "periodic") == "written"


@pytest.mark.asyncio
async def test_a_failed_write_leaves_the_previous_file_and_no_partial_one(world, monkeypatch):
    live = world.start(store=world.store)
    run_engine(live, 1)
    world.write(live)
    previous = world.store.path.read_bytes()
    population.apply_external(external("P000043", "x_note", "再来一条"))
    real = np.savez

    def torn(handle, **members):
        real(handle, **members)
        handle.flush()
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(state_file.np, "savez", torn)
    assert await population.save_snapshot(live, "periodic") == "failed"
    assert world.store.path.read_bytes() == previous
    assert list(world.path.glob(state_file.FILE + ".*")) == []
    monkeypatch.setattr(state_file.np, "savez", real)
    assert await population.save_snapshot(live, "periodic") == "written"
    (world.path / (state_file.FILE + ".abc.tmp")).write_bytes(b"left by a killed writer")
    world.store.clear_temporary()
    assert list(world.path.glob(state_file.FILE + ".*")) == []


def test_service_start_writes_on_shutdown_and_starts_from_the_file(tmp_path, monkeypatch):
    import asyncio

    from superline import app
    from superline.appapi import audit

    settings = config.Config(home=tmp_path, pop_n=N, doc_n=DOCTORS, detail_n=15, engine=False)
    for module in (config, db, audit):
        monkeypatch.setattr(module, "CONFIG", settings)
    monkeypatch.setattr(app, "_startup", [])
    monkeypatch.setattr(app, "_shutdown", [])
    monkeypatch.setattr(population, "_state", None)
    monkeypatch.setattr(clock, "_listeners", {})
    clock.init("2026-11-18T08:00:00+08:00")
    bus.reset()
    population.init()
    first = population.get_state()
    assert first.restored["path"] == "replay"
    run_engine(first, 2)
    asyncio.run(population._shutdown())
    assert (tmp_path / state_file.FILE).is_file()
    population.init()
    second = population.get_state()
    assert second.restored["path"] == "snapshot" and second.restored["tail_rows"] == 0
    asyncio.run(population._shutdown())
    records = [json.loads(line) for line in (tmp_path / "logs" / "superline.log").read_text().splitlines()]
    starts = [row for row in records if row["kind"] == "population_start"]
    writes = [row for row in records if row["kind"] == "population_snapshot"]
    assert [row["path"] for row in starts] == ["replay", "snapshot"] and all("seconds" in row for row in starts)
    assert writes[0]["outcome"] == "written" and writes[0]["bytes"] > 0 and writes[0]["covered_rowid"] > 0
    assert writes[1]["outcome"] == "unchanged"
