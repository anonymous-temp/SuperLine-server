import json
import struct
from collections import Counter
from pathlib import Path

import httpx
import numpy as np
import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from starlette.applications import Starlette

from scripts.pop_check import compare_portrait, recompute, rule_totals
from superline import bus, clock, config, db, population
from superline.population.generate import generate
from superline.population.state import Population

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def runtime(tmp_db, monkeypatch):
    clock.init("2026-11-18T08:00:00+08:00")
    bus.reset()
    state = Population(generate(500, 370, 20261118), tmp_db)
    monkeypatch.setattr(population, "_state", state)
    yield state
    state.close()
    bus.reset()


def test_scaled_portrait_and_coherence():
    small = generate(100, 100, 20261118)
    scaled = generate(20_000, 15_000, 20261118)
    assert compare_portrait(scaled) == []
    reference = rule_totals(small)
    actual = rule_totals(scaled)
    copies = np.count_nonzero(scaled["template"] != 255) // 100
    assert copies == 150  # the portrait disease's data-set share of the cohort
    assert all(passed * copies <= actual[name] for name, passed in reference.items())
    assert scaled["doctor_load"].sum() == 20_000
    assert np.count_nonzero(scaled["live"]) == 0  # nobody is live until his own ledger places him


def external(point, value, **data):
    return {
        "kind": "patient.checkin", "actor": {"type": "patient", "id": "P000043"},
        "source": "app", "data": {"point": point, "value": value, **data}, "text": "周叔提交记录",
    }


def test_batch_counts_reconcile_unsampled_events(runtime):
    before = runtime.snapshot()
    for i in range(450):
        index = 100 + i % 100
        runtime.event(index, "patient.checkin", {"point": "point_409", "value": 5.25 + i % 4})
        runtime.event(index, "patient.scale", {"scale": "PFMT", "points": {"point_716": "7天"}})
    runtime.stream.flush()
    batch = runtime.stream.history[-1]
    after = recompute(runtime.arrays)
    assert len(batch["events"]) == 200 and batch["dropped"] == 700
    for field, values in before["counts"].items():
        for key, value in values.items():
            assert value + batch["counts"].get(field, {}).get(key, 0) == after[field][key]
    assert before["field_counts"]["point_716"] + batch["field_counts"]["point_716"] == np.count_nonzero(runtime.arrays["ever:point_716"])


def test_external_live_exclusion_and_latest(runtime):
    before = runtime.snapshot()
    population.apply_external(external("x_leak_g", 1))
    population.apply_external(external("x_pads", 0))
    population.apply_external(external("x_pads", 5, observed_at="2026-08-01"))
    after = runtime.snapshot()
    assert population.state_of("P000043")["level"] == 0
    assert after["levels"][0] == before["levels"][0] + 1
    assert after["levels"][3] == before["levels"][3] - 1
    assert after["counts"]["point_639"]["sum"] == before["counts"]["point_639"]["sum"] - 2
    with runtime.transaction():
        runtime.engine.span(clock.now(), clock.now().replace(day=25))
    assert population.state_of("P000043")["level"] == 0
    assert all("P000043" not in (e["actor"]["id"], e.get("target", {}).get("id"))
               for e in bus.recent(2000) if e["source"] == "sim")


def test_transitions_replay(runtime, tmp_db):
    initial = runtime.snapshot()["counts"]
    population.mark_live("P000201")
    population.apply_external(external("x_leak_g", 1))
    population.apply_external(external("x_glucose", 8))
    with runtime.transaction():
        runtime.engine.span(clock.now(), clock.now().replace(day=25))
    expected = runtime.snapshot()
    values = [runtime.state_of(p) for p in ("P000043", "P000201", "P000127")]
    assert expected["counts"] != initial
    restored = Population(generate(500, 370, 20261118), tmp_db)
    try:
        for p, value in zip(("P000043", "P000201", "P000127"), values):
            assert restored.state_of(p) == value
        for key in ("counts", "current", "levels", "beacons"):
            assert restored.snapshot()[key] == expected[key]
    finally:
        restored.close()


@pytest.mark.asyncio
async def test_layout_binary_stability_and_migration(runtime, monkeypatch):
    monkeypatch.setattr(config.CONFIG, "secret", lambda name: "local-test")
    transport = httpx.ASGITransport(app=Starlette(routes=population.routes()))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/v1/layout")).status_code == 401
        layout = await client.get("/api/v1/layout?k=local-test")
        assert layout.status_code == 200
        assert sum(item["count"] for item in layout.json()["clusters"]) == 500
        path = "/api/v1/stars/overview.bin"
        first = (await client.get(path)).content
        assert first == (await client.get(path)).content
        assert struct.unpack_from("<4I", first) == (0x534C5354, 1, 500, 20)

        def zhou(body):
            return next(row for row in struct.iter_unpack("<3fIBBH", body[16:]) if row[3] == 43)

        population.apply_external(external("x_leak_g", 1))
        population.apply_external(external("x_pads", 0))
        second = (await client.get(path)).content
        assert zhou(first)[4] == 3 and zhou(second)[4] == 0
        assert zhou(first)[:3] != zhou(second)[:3]
        cluster = (await client.get("/api/v1/stars/cluster.bin?group=0")).content
        assert zhou(cluster)[:3] == zhou(second)[:3]
        assert (await client.get("/api/v1/patients/P000043")).json()["state"]["level"] == 0
        orbit = (await client.get("/api/v1/patients/P000043/orbit")).json()
        assert orbit["doctors"] and len(orbit["peers"]) <= 12
        assert (await client.get("/api/v1/doctors/overview.bin")).status_code == 200


@pytest.mark.asyncio
async def test_sse_reconnect_reset_and_schema(runtime, monkeypatch):
    from starlette.requests import Request
    from superline.population.api import stream

    monkeypatch.setattr(config.CONFIG, "secret", lambda name: "local-test")

    def request(cursor):
        return Request({"type": "http", "path": "/api/v1/stream", "query_string": b"k=local-test", "headers": [
            (b"last-event-id", str(cursor).encode()),
        ]})

    def publish():
        bus.publish({"kind": "system.clock", "actor": {"type": "system", "id": "clock"},
                     "data": {"from": clock.iso(), "to": clock.iso(), "rate": 1}, "text": "时钟已更新"})
        runtime.stream.flush()

    start = runtime.stream.seq
    publish()
    publish()
    response = await stream(request(start))
    it = response.body_iterator
    raw = await anext(it)
    assert "event: batch" in raw and f"id: {start + 1}" in raw
    assert f"id: {start + 2}" in await anext(it)
    batch = json.loads(raw.split("data: ", 1)[1])
    schemas = ROOT / "contracts" / "schemas"
    event = json.loads((schemas / "event.schema.json").read_text())
    schema = json.loads((schemas / "batch.schema.json").read_text())
    registry = Registry().with_resource(event["$id"], Resource.from_contents(event))
    Draft202012Validator(schema, registry=registry).validate(batch)
    await it.aclose()
    for _ in range(600):
        publish()
    response = await stream(request(start))
    assert "event: reset" in await anext(response.body_iterator)
    await response.body_iterator.aclose()


def test_detail_ledger_chronology_and_idempotency(runtime, tmp_db):
    from superline.population.detail import seed_details

    seed_details(runtime.arrays, 50, 20261118, tmp_db)
    rows = list(tmp_db.execute("SELECT * FROM facts ORDER BY id"))
    seed_details(runtime.arrays, 50, 20261118, tmp_db)
    assert len(rows) == tmp_db.execute("SELECT count(*) FROM facts").fetchone()[0]
    assert len({row["patient"] for row in rows}) == 50
    for row in rows:
        state = runtime.state_of(row["patient"])
        assert row["source_kind"] == "sim" and row["observed_at"] >= state["diagnosed_at"]
        point = row["point"]
        if point.startswith("point_") and 627 <= int(point[6:]) <= 741:
            assert state["surgery_at"] < row["observed_at"]
        if point in ("point_2", "point_3", "point_56"):
            assert row["observed_at"] >= state["drug_started_at"]
            if state["surgery_at"]:
                assert row["observed_at"] > state["surgery_at"]


def test_prescreen_distinguishes_unknown_from_failed(runtime):
    result = population.prescreen({"condition": "prostate_cancer", "stage_in": ["III"], "ecog_max": 1})
    expected = Counter()
    for i in range(1, 501):
        state = runtime.state_of(f"P{i:06}")
        stage, ecog = state["stage"], state["ecog"]
        if stage not in (None, "III") or (ecog is not None and ecog > 1):
            continue
        expected["uncertain" if stage is None or ecog is None else "eligible"] += 1
    assert result["eligible"] == expected["eligible"]
    assert result["uncertain"] == expected["uncertain"]
    assert len(result["patients_sample"]) == min(result["eligible"], 200)


def test_priority_overflow_and_published_external_event(runtime):
    start = runtime.stream.seq
    for _ in range(225):
        bus.publish({"kind": "trial.prescreen", "source": "system", "actor": {"type": "trial", "id": "SLT-0007"},
                     "data": {"trial_id": "SLT-0007", "eligible": 12}, "text": "试验初筛已完成"})
    e = bus.publish(external("x_glucose", 8))
    population.apply_external(e.copy())
    population.apply_external(e)
    for _ in range(2):
        runtime.stream.flush()
    batches = runtime.stream.after(start)
    assert [len(batch["events"]) for batch in batches] == [200, 26]
    assert sum(batch["dropped"] for batch in batches) == 0
    matching = [item for batch in batches for item in batch["events"] if item["id"] == e["id"]]
    assert len(matching) == 1 and matching[0]["beacon"] == {"kind": "glucose_high", "on": True}
    assert sum(batch["counts"].get("point_409", {}).get("sum", 0) for batch in batches) == pytest.approx(1.76)


@pytest.mark.asyncio
async def test_application_startup_advance_and_engine_switch(tmp_path, monkeypatch):
    from superline import app

    settings = config.Config(home=tmp_path, pop_n=200, doc_n=150, detail_n=15, engine=True)
    monkeypatch.setattr(config, "CONFIG", settings)
    monkeypatch.setattr(db, "CONFIG", settings)
    monkeypatch.setattr(app, "CONFIG", settings)
    monkeypatch.setattr(app, "_startup", [])
    monkeypatch.setattr(app, "_shutdown", [])
    monkeypatch.setattr(clock, "_listeners", {})
    monkeypatch.setattr(population, "_state", None)
    bus.reset()
    service = app.create_app()

    async with service.router.lifespan_context(service):
        assert population.snapshot()["totals"]["patients"] == 200
        run = population.get_state()
        population.mark_live("P000043")
        before = bus.recent()
        clock.set_rate(30)
        _, new = await clock.advance(days=8)
        assert run.engine.cursor >= new
        assert run.stream.seq > run.stream.released
        assert len(bus.recent()) > len(before)
        assert run.conn.execute("SELECT count(*) FROM facts WHERE source_kind='sim'").fetchone()[0] > 0
        assert run.conn.execute("SELECT count(*) FROM transitions WHERE field='level'").fetchone()[0] > 0
        # A live patient is driven by his own records only; the simulation never moves him.
        assert not run.conn.execute("SELECT 1 FROM transitions WHERE patient='P000043' AND field != 'live'").fetchone()

    settings.engine = False
    async with service.router.lifespan_context(service):
        last = bus.recent()
        await clock.advance(days=8)
        assert bus.recent() == last
    bus.reset()


def test_transition_storage_failure_keeps_state_and_bus_consistent(runtime, tmp_db):
    import sqlite3

    before = runtime.snapshot()
    tmp_db.execute("""CREATE TRIGGER fail_write BEFORE INSERT ON transitions
                      BEGIN SELECT RAISE(ABORT, 'test write failure'); END""")
    record = external("x_leak_g", 1)
    with pytest.raises(sqlite3.IntegrityError):
        population.apply_external(record)
    assert runtime.snapshot()["counts"] == before["counts"]
    assert runtime.snapshot()["levels"] == before["levels"]
    assert bus.recent() == []
    tmp_db.execute("DROP TRIGGER fail_write")
    population.apply_external(record)
    assert runtime.snapshot()["counts"] != before["counts"]


def test_cache_reuse_and_generator_version(tmp_path, monkeypatch):
    from superline.population import generate as module

    cache = tmp_path / "population.npz"
    first = module.load_or_generate(cache, 200, 150, 123)
    modified = cache.stat().st_mtime_ns
    second = module.load_or_generate(cache, 200, 150, 123)
    assert cache.stat().st_mtime_ns == modified
    assert all(np.array_equal(first[key], second[key], equal_nan=True) for key in first)
    monkeypatch.setattr(module, "VERSION", module.VERSION + 1)
    module.load_or_generate(cache, 200, 150, 123)
    with np.load(cache, allow_pickle=False) as stored:
        assert stored["identity"].tolist() == [module.VERSION, 200, 150, 123]


def test_engine_52_weeks_matches_world_model(runtime):
    from datetime import timedelta
    from superline import wm
    prostate = wm.specs.get("prostate_post_rp")

    arrays = runtime.arrays
    expected = arrays["level"].copy()
    rng = np.random.default_rng(20261118)
    for week in range(1, 53):
        at = clock.now() + timedelta(weeks=week)
        eligible = (~arrays["live"] & (arrays["disease"] == prostate.code) & (expected >= 0) & (arrays["surgery_day"] > 0)
                    & (arrays["surgery_day"] < at.date().toordinal()))
        expected[eligible] = wm.transition(prostate).step(
            expected[eligible], arrays["k_recovery"][eligible], arrays["adherence"][eligible], rng)
        for _ in runtime.engine.weekly(at):
            pass
    np.testing.assert_array_equal(arrays["level"], expected)
    assert runtime.level_counts()[:5] == np.bincount(expected[expected >= 0], minlength=5).tolist()
