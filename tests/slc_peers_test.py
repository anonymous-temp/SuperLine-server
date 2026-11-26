from heapq import nsmallest
from time import perf_counter

import numpy as np
import pytest

from superline import clock, db, ids, ledger, population, wm
from superline.config import CONFIG
from superline.population.generate import generate
from superline.population.detail import seed_details
from superline.population.state import Population
from superline.wm import _service as service
from superline.wm import _decay, specs
from superline.wm._inputs import number, observed_number, observed_value, read_facts, snapshot

PROSTATE = specs.get("prostate_post_rp")
DRIVER_POINTS = _decay.relevant(PROSTATE)
PAD_POINTS = _decay.measure(PROSTATE, "pads")
ZHOU = "P000043"


def derive_inputs(patient, rows, now, data):
    return _decay.derive(PROSTATE, rows, now, data)


def population_level(data):
    return _decay.population_level(PROSTATE, data)


population_measure = _decay.population_measure
weeks_since_surgery = _decay.weeks_since_surgery


def scalar_similarity(target, candidate):
    distances = []
    for left, right, scale in zip(target, candidate, (8, 15, None, None, 4)):
        if left is None or right is None:
            distances.append(0.5)
        elif scale is None:
            distances.append(float(left != right))
        else:
            distances.append(min(1.0, abs(left - right) / scale))
    return 1 - sum(distances) / len(distances)


def scalar_peers(patient, k):
    now = clock.now()
    rows = snapshot(read_facts(patient, relevant=DRIVER_POINTS | {"point_147", "point_3"}), now)
    data = population.state_of(patient)
    inputs = derive_inputs(patient, rows, now, data)
    age = observed_number(rows, ("x_age",))
    target = (inputs.week, age if age is not None else number(data.get("age")),
              data.get("stage") or observed_value(rows, ("point_147",)),
              data.get("regimen") or observed_value(rows, ("point_3",)), inputs.level)

    def matches():
        for candidate in population.detail_patient_ids():
            if candidate == patient:
                continue
            data = population.state_of(candidate)
            if data["disease"] != PROSTATE.id:
                continue
            profile = (weeks_since_surgery(data), number(data.get("age")), data.get("stage"),
                       data.get("regimen"), population_level(data))
            yield scalar_similarity(target, profile), candidate, profile[0], data

    matched = nsmallest(k, matches(), key=lambda row: (-row[0], row[1]))
    own_pads = observed_number(rows, PAD_POINTS)
    if own_pads is None:
        own_pads = population_measure(data, ("pads", *PAD_POINTS))
    pads = [value for *_, row in matched if (value := population_measure(row, ("pads", *PAD_POINTS))) is not None]
    percentile = None if own_pads is None or not pads else round(
        100 * sum((value > own_pads) + 0.5 * (value == own_pads) for value in pads) / len(pads), 2)
    return {
        "peers": [
            {"patient": candidate, "similarity": score, "weeks_since_surgery": week,
             "level_path": service.level_path(candidate, row, now)}
            for score, candidate, week, row in matched[:50]
        ],
        "position": {"percentile": percentile, "of_point": "x_pads"},
    }


@pytest.fixture
def sample(tmp_path, monkeypatch):
    monkeypatch.setattr(CONFIG, "home", tmp_path)
    clock.init("2026-11-18T08:00:00+08:00")
    conn = db.connect()
    arrays = generate(1500, 600, CONFIG.seed)
    seed_details(arrays, 1000, CONFIG.seed, conn)
    pop = Population(arrays, conn)
    monkeypatch.setattr(population, "_state", pop)
    yield pop
    pop.close()
    db.close_all()


def test_vector_peers_equal_scalar_and_materialize_only_displayed(sample, monkeypatch):
    roster = population.detail_patient_ids()
    other = roster[0]
    last = ids.patient_num(roster[-1]) - 1
    # Project missing-level fallback, missing pads, and decimal rounding.
    sample.arrays["level"][last-2:last+1] = -1
    sample.arrays["x_pads"][last-2:last+1] = [np.nan, 1.00049, 2.00051]
    sample.arrays["x_leak_g"][last-2:last+1] = [2.0, 10.0, 20.0]
    calls = []
    get = population.state_of

    def counted(patient):
        calls.append(patient)
        return get(patient)

    for patient, k in ((ZHOU, 200), (other, 1200), (other, 3)):
        start = perf_counter()
        with monkeypatch.context() as patch:
            patch.setattr(population, "state_of", counted)
            actual = wm.peers({"patient": patient, "k": k})
        vector_ms = (perf_counter() - start) * 1000
        start = perf_counter()
        expected = scalar_peers(patient, k)
        print(f"sample k={k}: scalar {(perf_counter()-start)*1000:.2f} ms, vector {vector_ms:.2f} ms")
        assert {key: actual[key] for key in expected} == expected
        assert calls == [patient, *(p["patient"] for p in actual["peers"])]
        calls.clear()


def test_peers_cache_reuses_day_and_invalidates_on_fact_and_rebuild(sample, monkeypatch):
    req = {"patient": ZHOU, "k": 3}
    wm.peers(req)
    traces = []
    sample.conn.set_trace_callback(traces.append)
    with monkeypatch.context() as patch:
        patch.setattr(service, "level_path", lambda *args: pytest.fail("cache missed"))
        wm.peers(req)
    assert not any("SELECT DISTINCT patient FROM facts" in sql for sql in traces)
    sample.conn.set_trace_callback(None)
    original = service.level_path
    checked = []

    def path(*args):
        checked.append(args[0])
        return original(*args)

    monkeypatch.setattr(service, "level_path", path)
    ledger.add_fact(ZHOU, "x_pads", 1, str(clock.today()), "checkin", request_id="slc-peer-write")
    wm.peers(req)
    assert len(checked) == 3

    seed_details(sample.arrays, 2, CONFIG.seed, sample.conn)
    replacement = Population(sample.arrays, sample.conn)
    try:
        monkeypatch.setattr(population, "_state", replacement)
        assert len(population.detail_patient_ids()) == 2
        assert len(wm.peers(req)["peers"]) == 2
    finally:
        replacement.close()
