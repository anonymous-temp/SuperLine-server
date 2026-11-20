"""Read-only world-model queries over the ledger and population."""

from collections import OrderedDict
from copy import deepcopy
from time import monotonic
from weakref import WeakKeyDictionary

import numpy as np

from superline import clock, config, db, ids, points, population
from superline.population.generate import REGIMENS, STAGES

from ._inputs import (
    DRIVER_POINTS,
    LEAK_POINTS,
    PAD_POINTS,
    Fact,
    RequestError,
    cutoff,
    derive_inputs,
    integer,
    latest,
    number,
    observed_number,
    observed_value,
    patient_id,
    population_level,
    population_measure,
    read_facts,
    snapshot,
    timestamp,
)
from ._model import SAMPLE_SIZE, Forecast, delay_seconds, goal_distribution, metadata, path_values, prepare, stream, summarize

BASELINE_DAYS = 90
MATCH_ON = ("weeks_since_surgery", "age", "stage", "regimen", "level")
COMPARISON_WEEKS = 52
COMPARISON_PATHS = 1000
PEERS_TTL = 60
PEERS_CACHE_LIMIT = 128
_peer_caches = WeakKeyDictionary()


def state(req, *, now=None):
    now = now or clock.now()
    patient = patient_id(req)
    as_of = cutoff(req["as_of"], now) if "as_of" in req else now
    current = as_of == now
    rows = snapshot(read_facts(patient, history=not current, relevant=DRIVER_POINTS), as_of)
    inputs = derive_inputs(patient, rows, as_of, population.state_of(patient), current=current)
    drivers = [latest(rows, keys) for keys in (PAD_POINTS, LEAK_POINTS, ("x_pfmt_sets",), ("point_182",), ("x_age",))]
    return {
        "patient": patient, "as_of": clock.iso(as_of), "level": inputs.level,
        "level_probs": [float(inputs.level == level) for level in range(5)],
        "k_recovery": {"mean": inputs.k, "lo": inputs.k * 0.75, "hi": inputs.k * 1.25},
        "adherence": {"mean": inputs.adherence, "lo": max(0.0, inputs.adherence - 0.15),
                      "hi": min(1.0, inputs.adherence + 0.15)},
        "drivers": [fact.public for fact in drivers if fact is not None],
        **metadata(now),
    }


def predict(req, *, now=None):
    now = now or clock.now()
    forecast = prepare(req, now)
    paths = forecast.paths(forecast.n, forecast.generator())
    return {
        **forecast.header, **summarize(forecast, paths), "paths_sample": path_values(paths[:SAMPLE_SIZE]), **metadata(now),
    }


async def predict_stream(req, *, now=None):
    now = now or clock.now()
    forecast = prepare(req, now)
    async for line in stream(forecast, now, delay_seconds()):
        yield line


def baseline(req, *, now=None):
    now = now or clock.now()
    patient = patient_id(req)
    point = req.get("point")
    if not isinstance(point, str) or point not in points.ALL:
        raise RequestError("指标不存在。")
    rows = snapshot(read_facts(patient, point=point), now)
    last = rows[-1] if rows else None
    window = [fact for fact in rows if (now.date() - fact.observed.date()).days < BASELINE_DAYS]
    values = [value for fact in window if (value := number(fact.value)) is not None]
    p25, median, p75 = np.quantile(values, [0.25, 0.5, 0.75]).tolist() if values else (None, None, None)
    last_number = number(last.value) if last else None
    return {
        "point": point, "median": median, "p25": p25, "p75": p75, "n": len(values),
        "window_days": BASELINE_DAYS, "last": {key: value for key, value in last.public.items() if key != "point"} if last else None,
        "delta_vs_median": last_number - median if last_number is not None and median is not None else None,
        **metadata(now),
    }


def level_path(patient: str, data: dict, now) -> list:
    path = data.get("level_path")
    if path is not None and len(path):
        return [int(level) if level is not None and level in range(5) else None for level in path]

    rows = snapshot(read_facts(patient, relevant=frozenset((*PAD_POINTS, *LEAK_POINTS))), now)
    pad_count, leak, levels = None, None, []
    for fact in rows:
        if fact.point in PAD_POINTS:
            pad_count = number(fact.value)
        else:
            leak = number(fact.value)
        level = points.continence_level(pad_count, leak)
        if level is not None and (not levels or levels[-1] != level):
            levels.append(level)

    level = population_level(data)
    if level is not None and (not levels or levels[-1] != level):
        levels.append(level)
    return levels


def _measurements(arrays, indexes, keys):
    values = np.full(indexes.size, np.nan)
    for key in keys:
        column = arrays[key][indexes].astype(np.float64)
        values = np.where(np.isnan(values) & np.isfinite(column), column, values)
    # state_of rounds the underlying measurements to three decimals before exposing them.
    return np.round(values, 3)


def _candidate_profiles(pop, patient, day):
    roster = np.asarray(population.detail_patient_ids(), dtype="U7")
    if not len(roster):
        return roster, tuple(np.empty(0) for _ in MATCH_ON), np.empty(0)
    indexes = np.fromiter((ids.patient_num(p) - 1 for p in roster), dtype=np.intp, count=len(roster))
    keep = (roster != patient) & (indexes >= 0) & (indexes < pop.n)
    roster, indexes = roster[keep], indexes[keep]

    arrays = pop.arrays
    surgery = arrays["surgery_day"][indexes]
    weeks = np.where(surgery != 0, np.maximum(0, (day.toordinal() - surgery) / 30.4375 * 365.25 / 84), np.nan)
    age = arrays["age"][indexes]
    stage = np.asarray((*STAGES, None), dtype=object)[arrays["stage"][indexes]]
    regimen = np.asarray((*REGIMENS, None), dtype=object)[arrays["regimen"][indexes]]
    pads = _measurements(arrays, indexes, PAD_POINTS)
    levels = arrays["level"][indexes].astype(np.float64)
    unknown = (levels < 0) | (levels > 4)
    if unknown.any():
        leak = _measurements(arrays, indexes[unknown], LEAK_POINTS)
        pad = pads[unknown]
        pad_level = np.where(np.isnan(pad), -1, np.searchsorted([0, 1, 2, 4], pad, side="left"))
        leak_level = np.where(np.isnan(leak), -1, np.searchsorted([np.nextafter(2., 0.), 10, 20, 50], leak, side="left"))
        fallback = np.maximum(pad_level, leak_level)
        levels[unknown] = np.where(fallback < 0, np.nan, fallback)
    return roster, (weeks, age, stage, regimen, levels), pads


def _peer_scores(target, profiles):
    total = np.zeros(len(profiles[0]))
    correction = np.zeros_like(total)
    for left, right, scale in zip(target, profiles, (8, 15, None, None, 4)):
        if left is None:
            distance = np.full_like(total, 0.5)
        elif scale is None:
            distance = np.where(np.equal(right, None), 0.5, right != left if isinstance(left, str) else 1.0)
        else:
            distance = np.where(np.isnan(right), 0.5, np.minimum(1.0, np.abs(left - right) / scale))
        # Match Python's compensated float sum so roundoff cannot reorder tied profiles.
        partial = total + distance
        correction += np.where(total >= distance, (total - partial) + distance, (distance - partial) + total)
        total = partial
    return 1 - (total + correction) / len(MATCH_ON)


def peers(req, *, refresh_after=PEERS_TTL, now=None):
    now = now or clock.now()
    patient = patient_id(req)
    k = integer(req.get("k", 200), 1, 400_000, "同伴数量必须是 1 到 400000 之间的整数。")
    pop = population.get_state()
    with pop.lock:
        cache = _peer_caches.setdefault(pop, OrderedDict())
        last_fact = db.connect().execute("SELECT max(id) FROM facts").fetchone()[0]
        key = (patient, now.date(), k, last_fact, pop.external_revision)
        stamp = monotonic()
        cached = cache.get(key)
        if cached is None or stamp - cached[0] >= refresh_after:
            cached = cache[key] = stamp, _compute_peers(pop, patient, k, now)
        cache.move_to_end(key)
        if len(cache) > PEERS_CACHE_LIMIT:
            cache.popitem(last=False)
    return {**deepcopy(cached[1]), **metadata(now)}


def _compute_peers(pop, patient, k, now):
    rows = snapshot(read_facts(patient, relevant=DRIVER_POINTS | {"point_147", "point_3"}), now)
    data = population.state_of(patient)
    inputs = derive_inputs(patient, rows, now, data)
    age = observed_number(rows, ("x_age",))
    stage, regimen = data.get("stage"), data.get("regimen")
    target = (
        inputs.week, age if age is not None else number(data.get("age")),
        stage if stage is not None else observed_value(rows, ("point_147",)),
        regimen if regimen is not None else observed_value(rows, ("point_3",)), inputs.level,
    )

    candidates, profiles, pads = _candidate_profiles(pop, patient, now.date())
    scores = _peer_scores(target, profiles)
    matched = np.lexsort((candidates, -scores))[:k]
    weeks = profiles[0]
    own_pads = observed_number(rows, PAD_POINTS)
    if own_pads is None:
        own_pads = population_measure(data, ("pads", *PAD_POINTS))
    pads = pads[matched]
    pads = pads[np.isfinite(pads)]
    percentile = None
    if own_pads is not None and pads.size:
        ahead = np.count_nonzero(pads > own_pads)
        tied = np.count_nonzero(pads == own_pads)
        percentile = round(100 * (ahead + 0.5 * tied) / pads.size, 2)
    peers = []
    for index in matched[:50]:
        candidate = str(candidates[index])
        peers.append({
            "patient": candidate, "similarity": float(scores[index]),
            "weeks_since_surgery": number(weeks[index]),
            "level_path": level_path(candidate, population.state_of(candidate), now),
        })
    return {"k": k, "match_on": list(MATCH_ON), "peers": peers,
            "position": {"percentile": percentile, "of_point": "x_pads"}}



def median_for(patient, inputs):
    forecast = Forecast(patient, COMPARISON_WEEKS, COMPARISON_PATHS, None, config.CONFIG.seed, inputs)
    return goal_distribution(forecast.paths(forecast.n, forecast.generator()))["weeks_to_goal"]["median"]


def impact(req):
    now = clock.now()
    patient = patient_id(req)
    candidate = req.get("fact")
    if not isinstance(candidate, dict):
        raise RequestError("请提供要比较的事实。")
    point = candidate.get("point")
    if not isinstance(point, str) or point not in points.ALL:
        raise RequestError("指标不存在。")
    value = candidate.get("value")
    kind = points.ALL[point]
    if kind.check(value) or (kind.kind == "number" and number(value) is None):
        raise RequestError("事实的值不符合指标要求。")
    observed_at = candidate.get("observed_at")
    observed = timestamp(observed_at)
    if observed > now:
        raise RequestError("观察时间不能晚于现在。")

    rows = read_facts(patient, relevant=DRIVER_POINTS)
    data = population.state_of(patient)
    hypothetical = Fact(max((fact.id for fact in rows), default=0) + 1, point, value, observed_at, observed, now)
    before = derive_inputs(patient, snapshot(rows, now), now, data)
    after = derive_inputs(patient, snapshot([*rows, hypothetical], now), now, data)
    compared = [
        ("pads", before.start["pads"], after.start["pads"]),
        ("level", before.level, after.level),
        ("k_recovery", before.k, after.k),
        ("adherence", before.adherence, after.adherence),
    ]
    before_median = median_for(patient, before)
    after_median = before_median if before == after else median_for(patient, after)
    return {
        "changed": [{"what": what, "before": a, "after": b} for what, a, b in compared if a != b],
        "forecast_shift": {"weeks_to_goal_median": [before_median, after_median]},
        **metadata(now),
    }


def attribution(req):
    now = clock.now()
    patient = patient_id(req)
    before_ts = cutoff(req.get("before_ts"), now)
    after_ts = cutoff(req.get("after_ts"), now)
    if before_ts > after_ts:
        raise RequestError("起始时间不能晚于结束时间。")

    rows = read_facts(patient, history=True, relevant=DRIVER_POINTS)
    before_rows, after_rows = snapshot(rows, before_ts), snapshot(rows, after_ts)
    data = population.state_of(patient)
    before = derive_inputs(patient, before_rows, before_ts, data, current=before_ts == now)
    after = derive_inputs(patient, after_rows, after_ts, data, current=after_ts == now)
    before_median, after_median = median_for(patient, before), median_for(patient, after)
    delta = None if before_median is None or after_median is None else after_median - before_median

    before_ids = {fact.id for fact in before_rows}
    effects = []
    if after_median is not None:
        medians = {after: after_median}
        for fact in after_rows:
            if fact.id in before_ids:
                continue
            inputs = derive_inputs(patient, snapshot(rows, after_ts, omit=fact.id), after_ts, data, current=after_ts == now)
            if inputs not in medians:
                medians[inputs] = median_for(patient, inputs)
            without = medians[inputs]
            if without is not None and without != after_median:
                effects.append((abs(without - after_median), fact))
    total = sum(effect for effect, _ in effects)
    contributions = [
        {"fact_id": fact.id, "point": fact.point, "share": effect / total}
        for effect, fact in sorted(effects, key=lambda item: (-item[0], item[1].id))
    ]
    return {"delta": {"weeks_to_goal_median": delta}, "contributions": contributions, **metadata(now)}
