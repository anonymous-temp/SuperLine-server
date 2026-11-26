import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter
from threading import RLock
from unittest.mock import Mock

import httpx
import numpy as np
import pytest

from superline import app, clock, config, ids, ledger, population, wm
from superline.wm import _service
from tests.test_contracts import validator

ROOT = Path(__file__).resolve().parents[1]
PATIENT = "P000043"
NOW = datetime(2026, 11, 18, 9, tzinfo=clock.TZ)
PREDICT = {"patient": PATIENT, "weeks": 52, "seed": 561}
CANDIDATES = tuple(ids.patient(i) for i in range(44, 100))
FACT = {"point": "x_pads", "value": 1, "observed_at": NOW.date().isoformat()}


@pytest.fixture
def sources(monkeypatch):
    cohort = json.loads((ROOT / "data/seed/cohort.json").read_text())
    zhou = next(patient for patient in cohort["patients"] if patient["id"] == "P043")
    rows = []

    def add(fact, recorded_at=None, source_kind="seed", **fields):
        row = {
            **fact, "patient": PATIENT, "id": len(rows) + 1, "source_kind": source_kind,
            "recorded_at": recorded_at or f"{fact['observed_at']}T08:00:00+08:00",
            "status": "active", **fields,
        }
        rows.append(row)
        return row

    for fact in zhou["facts"]:
        add(fact)

    # The previous service's daily check-in rule, continued through Nov 17.
    pads = [3, 3, 2, 3, 3, 2, 3, 2, 3, 2, 2, 3, 2, 3, 2, 2, 3, 2,
            2, 2, 3, 2, 2, 3, 2, 2, 2, 3, 2, 2, 2, 2, 3, 2, 2]
    nocturia = [2, 2, 3, 2, 2, 2, 1, 2, 2, 3, 2, 2, 2, 2, 1, 2, 2, 2, 3,
                2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2]
    sets = [1, 0, 0, 0, 1, 0, 0]
    day = NOW.date() - timedelta(days=31)
    for i in range(31):
        date = (day + timedelta(days=i)).isoformat()
        for point, values in [("x_pads", pads), ("x_nocturia", nocturia), ("x_pfmt_sets", sets)]:
            add({"point": point, "value": values[i % len(values)], "observed_at": date}, source_kind="checkin")

    def facts(patient, point=None, since=None, until=None, status="active"):
        return [
            row.copy() for row in reversed(rows)
            if row["patient"] == patient and row["status"] == status
            and (point is None or row["point"] == point)
            and (since is None or row["observed_at"] >= since)
            and (until is None or row["observed_at"] <= until)
        ]

    def state_of(patient):
        if patient == PATIENT:
            return {"age": 68, "regimen": "adt+arpi"}
        if patient not in CANDIDATES:
            return {}
        offset = ids.patient_num(patient) - 44
        return {
            "weeks_since_surgery": 12 + offset % 5, "age": 68 + offset % 9,
            "stage": "III" if offset % 3 else "II",
            "regimen": "adt+arpi" if offset != 1 else "adt",
            "level": 3 if offset % 2 == 0 else 2, "k_recovery": 0.12, "adherence": 0.45,
            "points": {"point_639": 1 + offset % 4}, "level_path": [4, 3, 2],
        }

    def candidate_profiles(_pop, patient, _day, _spec):
        candidates = [p for p in population.detail_patient_ids() if p != patient]
        profiles = [state_of(p) for p in candidates]
        fields = tuple(np.array([row[key] for row in profiles]) for key in wm.specs.get("prostate_post_rp").raw["peers"]["match_on"])
        return np.array(candidates), fields, np.array([row["points"]["point_639"] for row in profiles])

    pop = Mock(lock=RLock(), external_revision=0)
    monkeypatch.setattr(population, "get_state", lambda: pop)
    monkeypatch.setattr(_service, "_candidate_profiles", candidate_profiles)
    monkeypatch.setattr(ledger, "facts", facts)
    monkeypatch.setattr(population, "state_of", state_of)
    monkeypatch.setattr(population, "detail_patient_ids", lambda: iter(CANDIDATES), raising=False)
    monkeypatch.setattr(clock, "now", lambda: NOW)
    return rows, add


@pytest.fixture
def application(sources, monkeypatch):
    monkeypatch.setattr(config.CONFIG, "secret", lambda _name: "local-operator")
    return app.create_app()


def assert_metadata(payload):
    assert payload["model"]["name"] == "placeholder"
    assert payload["model"]["estimate"] is True
    assert payload["model"]["version"]
    assert payload["server_time"] == clock.iso(NOW)
    assert payload["today"] == NOW.date().isoformat()


@pytest.mark.parametrize(("name", "params", "fields"), [
    ("state", {}, {"patient", "as_of", "level", "level_probs", "k_recovery", "adherence", "drivers"}),
    ("predict", {"weeks": 12}, {"patient", "weeks", "n", "scenario", "start", "quantiles", "goal", "paths_sample"}),
    ("baseline", {"point": "x_pads"}, {"point", "median", "p25", "p75", "n", "window_days", "last", "delta_vs_median"}),
    ("peers", {}, {"k", "match_on", "peers", "position"}),
    ("impact", {"fact": FACT}, {"changed", "forecast_shift"}),
    ("attribution", {"before_ts": "2026-11-17T09:00:00+08:00", "after_ts": NOW.isoformat()}, {"delta", "contributions"}),
])
async def test_http_contract_and_python_entrypoints(application, name, params, fields):
    body = {"patient": PATIENT, **params}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://wm") as client:
        assert (await client.post(f"/wm/v1/{name}", json=body)).status_code == 401
        accepted = await client.post(f"/wm/v1/{name}?k=local-operator", json=body)
        assert accepted.status_code == 200
        response = await client.post(f"/wm/v1/{name}", json=body)
    assert response.status_code == 200
    result = response.json()
    assert result == getattr(wm, name)(body)
    assert fields <= result.keys()
    assert_metadata(result)
    if name == "predict":
        validator("predict").validate(result)


@pytest.mark.parametrize("params", [
    {"weeks": 3}, {"n": 0}, {"n": 2001}, {"scenario": {"pfmt_sets_per_day": 7}},
    {"scenario": {"pfmt_sets_per_day": True}}, {"stream": "true"}, {"seed": 1.5},
])
async def test_bad_predict_requests_are_rejected_before_streaming(application, params):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://wm") as client:
        response = await client.post("/wm/v1/predict?k=local-operator", json={**PREDICT, "stream": True, **params})
    assert response.status_code == 400
    assert_metadata(response.json())


def test_state_uses_ledger_and_population(sources):
    current = wm.state({"patient": PATIENT})
    assert current["level"] == 3
    assert len(current["level_probs"]) == 5 and sum(current["level_probs"]) == 1
    assert {"x_pads", "x_pfmt_sets", "point_182", "x_age"} <= {row["point"] for row in current["drivers"]}
    assert 0 < current["adherence"]["mean"] < 0.2
    assert current["k_recovery"]["lo"] <= current["k_recovery"]["mean"] <= current["k_recovery"]["hi"]
    historical = wm.state({"patient": PATIENT, "as_of": "2026-10-17"})
    assert historical["level"] is None
    assert all(d["observed_at"] <= "2026-10-17" for d in historical["drivers"])
    other = wm.state({"patient": CANDIDATES[0]})
    assert other["k_recovery"]["mean"] == 0.12
    assert other["adherence"]["mean"] == 0.45
    assert other["level"] == 3


def test_predict_is_deterministic_and_scenarios_fork_monotonically(sources):
    scenarios = [wm.predict({**PREDICT, "scenario": {"pfmt_sets_per_day": sets}}) for sets in range(7)]
    assert scenarios[3] == wm.predict({**PREDICT, "scenario": {"pfmt_sets_per_day": 3}})
    assert all(result["start"] == scenarios[0]["start"] for result in scenarios)
    assert scenarios[0]["quantiles"] != wm.predict({**PREDICT, "seed": 77, "scenario": {"pfmt_sets_per_day": 0}})["quantiles"]
    medians = [result["goal"]["weeks_to_goal"]["median"] for result in scenarios]
    assert medians == sorted(medians, reverse=True) and medians[0] > medians[-1]
    for result in scenarios:
        assert len(result["paths_sample"]) == 50
        assert all(path[0] == result["start"]["pads"] and min(path) >= 0 for path in result["paths_sample"])
        assert result["goal"]["definition"] == "连续 7 天每天不超过 1 片垫"
        probabilities = result["goal"]["p_by_week"]
        assert len(probabilities) == len(result["quantiles"]["weeks"]) == 53
        assert probabilities[0] == 0 and probabilities == sorted(probabilities)
        assert probabilities[-1] + result["goal"]["weeks_to_goal"]["never_within_horizon"] == pytest.approx(1)


def test_short_horizon_censors_goal_and_unknown_state_is_unassessed(sources):
    short = wm.predict({**PREDICT, "weeks": 4, "scenario": {"pfmt_sets_per_day": 0}})
    assert short["goal"]["weeks_to_goal"]["median"] is None
    unknown = wm.predict({**PREDICT, "patient": "P000001", "n": 1})
    assert unknown["start"]["pads"] is None
    assert unknown["start"]["level"] is None
    assert unknown["goal"]["weeks_to_goal"]["median"] is None


@pytest.mark.parametrize("n", [1, 39, 40, 41, 240, 441])
async def test_stream_batches_and_summary_equal_non_streaming(sources, n):
    body = {**PREDICT, "n": n, "stream": True}
    lines = [line async for line in wm.predict_stream(body)]
    assert [line["type"] for line in lines] == ["meta", *(["paths"] * ((max(0, n - 40) + 199) // 200 + 1)), "summary", "end"]
    for line in lines:
        validator("predict-line").validate(line)
        assert_metadata(line)
    offset, paths = 0, []
    for batch in lines[1:-2]:
        assert batch["from"] == offset and 1 <= len(batch["paths"]) <= 200
        paths.extend(batch["paths"])
        offset += len(batch["paths"])
    assert len(lines[1]["paths"]) == min(40, n)
    assert len(paths) == n
    result = wm.predict(body)
    assert lines[0]["start"] == result["start"]
    assert result["paths_sample"] == paths[:50]
    assert result["quantiles"] == lines[-2]["quantiles"]
    assert result["goal"] == lines[-2]["goal"]


async def test_http_stream_sends_first_batch_while_later_batches_are_pending(application, monkeypatch):
    monkeypatch.setenv("SUPERLINE_WM_DELAY_MS", "200")
    from superline.wm._model import Forecast

    generated = []
    generate = Forecast.draw

    def track_generation(forecast, size, rng):
        generated.append(size)
        return generate(forecast, size, rng)

    monkeypatch.setattr(Forecast, "draw", track_generation)
    body = json.dumps({**PREDICT, "stream": True, "n": 441}).encode()
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1", "method": "POST", "scheme": "http", "path": "/wm/v1/predict",
        "root_path": "", "query_string": b"k=local-operator",
        "headers": [(b"content-type", b"application/json")],
    }
    arrivals = []
    first_batch = asyncio.Event()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            assert message["status"] == 200
            assert dict(message["headers"])[b"content-type"] == b"application/x-ndjson"
        elif message["body"]:
            line = json.loads(message["body"])
            validator("predict-line").validate(line)
            assert_metadata(line)
            arrivals.append((line, perf_counter() - started))
            if line["type"] == "paths":
                first_batch.set()

    started = perf_counter()
    task = asyncio.create_task(application(scope, receive, send))
    try:
        await asyncio.wait_for(first_batch.wait(), timeout=0.3)
        assert not task.done()
        assert generated == [40]
        assert [len(line["paths"]) for line, _ in arrivals if line["type"] == "paths"] == [40]
        await asyncio.wait_for(task, timeout=2)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    timings = [elapsed for line, elapsed in arrivals if line["type"] == "paths"]
    assert len(timings) == 4 and timings[0] < 0.3 and timings[-1] >= 0.8
    assert all(b - a >= 0.18 for a, b in zip(timings, timings[1:]))
    assert generated == [40, 200, 200, 1]
    print("ASGI path batches (ms):", ", ".join(f"{elapsed * 1000:.2f}" for elapsed in timings))


def test_full_1000_by_52_prediction_latency(sources):
    wm.predict(PREDICT)
    timings = []
    for _ in range(7):
        started = perf_counter()
        result = wm.predict(PREDICT)
        timings.append(perf_counter() - started)
    assert result["n"] == 1000 and len(result["quantiles"]["weeks"]) == 53
    assert np.median(timings) < 0.030, timings


def test_baseline_window_latest_and_empty(sources):
    result = wm.baseline({"patient": PATIENT, "point": "x_pads"})
    assert result["n"] == 31
    assert result["p25"] <= result["median"] <= result["p75"]
    assert result["last"] == {"value": 2, "observed_at": "2026-11-17"}
    assert result["delta_vs_median"] == result["last"]["value"] - result["median"]
    assert result["window_days"] >= 31
    assert wm.baseline({"patient": PATIENT, "point": "x_note"})["median"] is None


def test_peers_match_rank_and_limit(sources):
    result = wm.peers({"patient": PATIENT})
    assert result["k"] == 200 and len(result["peers"]) == 50
    assert result["match_on"] == ["weeks_since_surgery", "age", "stage", "regimen", "level"]
    assert all(row["patient"] in CANDIDATES and row["level_path"] == [4, 3, 2] for row in result["peers"])
    scores = [row["similarity"] for row in result["peers"]]
    assert scores == sorted(scores, reverse=True) and scores[0] > scores[-1]
    assert result["position"] == {"percentile": pytest.approx(62.5), "of_point": "x_pads"}
    assert len(wm.peers({"patient": PATIENT, "k": 3})["peers"]) == 3


def test_peers_can_use_bounded_population_roster(sources, monkeypatch):
    monkeypatch.setattr(population, "detail_patient_ids", lambda: CANDIDATES[1::13])
    result = wm.peers({"patient": PATIENT})
    assert {row["patient"] for row in result["peers"]} == set(CANDIDATES[1::13])


def test_today_one_pad_advances_goal_and_leads_attribution_without_writing(sources):
    rows, add = sources
    count = len(rows)
    impact = wm.impact({"patient": PATIENT, "fact": FACT})
    before, after = impact["forecast_shift"]["weeks_to_goal_median"]
    assert before > after
    assert any(change["what"] == "pads" and change["after"] < change["before"] for change in impact["changed"])
    assert len(rows) == count

    pad = add(FACT, recorded_at=NOW.isoformat(), source_kind="checkin")
    add({"point": "x_note", "value": "今天打卡", "observed_at": FACT["observed_at"]}, recorded_at=NOW.isoformat())
    result = wm.attribution({
        "patient": PATIENT, "before_ts": (NOW - timedelta(minutes=1)).isoformat(), "after_ts": NOW.isoformat(),
    })
    assert result["delta"]["weeks_to_goal_median"] == after - before
    assert result["contributions"][0] == {"fact_id": pad["id"], "point": "x_pads", "share": 1.0}


def test_historical_correction_uses_recorded_time(sources):
    rows, add = sources
    old = next(row for row in rows if row["point"] == "x_pads" and row["observed_at"] == "2026-11-17")
    old["status"] = "superseded"
    correction = add({**FACT, "observed_at": old["observed_at"]}, recorded_at=NOW.isoformat(), supersedes=old["id"])
    result = wm.attribution({
        "patient": PATIENT, "before_ts": (NOW - timedelta(minutes=1)).isoformat(), "after_ts": NOW.isoformat(),
    })
    assert result["delta"]["weeks_to_goal_median"] < 0
    assert result["contributions"] == [{"fact_id": correction["id"], "point": "x_pads", "share": 1.0}]


def test_weekly_transition_vectorization_and_long_term_distribution():
    rng = np.random.default_rng(30)
    levels = np.arange(400_000, dtype=np.int32) % 5
    k = rng.uniform(0.03, 0.22, size=levels.size).astype(np.float32)
    adh = rng.uniform(0, 1, size=levels.size).astype(np.float32)
    started = perf_counter()
    levels = wm.transition(wm.specs.get("prostate_post_rp")).step(levels, k, adh, rng)
    elapsed = perf_counter() - started
    assert elapsed < 0.05, elapsed
    for _ in range(51):
        levels = wm.transition(wm.specs.get("prostate_post_rp")).step(levels, k, adh, rng)
    histogram = np.bincount(levels, minlength=5)
    assert len(histogram) == 5 and histogram.min() > 0
    step = wm.transition(wm.specs.get("prostate_post_rp")).step
    assert int(step(np.asarray(-1), np.asarray(0.1), np.asarray(0.5), rng)) == -1
    scalar_rng, vector_rng = np.random.default_rng(72), np.random.default_rng(72)
    scalar = [int(step(np.asarray(level), np.asarray(0.1), np.asarray(0.5), scalar_rng)) for level in range(5)]
    vector = wm.transition(wm.specs.get("prostate_post_rp")).step(np.arange(5), np.full(5, 0.1), np.full(5, 0.5), vector_rng)
    assert scalar == vector.tolist()
