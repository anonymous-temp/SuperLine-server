"""Read-only world-model queries over the ledger and population."""

from heapq import nsmallest

import numpy as np

from superline import clock, config, ids, points, population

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
    weeks_since_surgery,
)
from ._model import SAMPLE_SIZE, Forecast, delay_seconds, goal_distribution, metadata, path_values, prepare, stream, summarize

BASELINE_DAYS = 90
MATCH_ON = ("weeks_since_surgery", "age", "stage", "regimen", "level")
COMPARISON_WEEKS = 52
COMPARISON_PATHS = 1000


def state(req):
    now = clock.now()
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


def predict(req):
    now = clock.now()
    forecast = prepare(req, now)
    paths = forecast.paths(forecast.n, forecast.generator())
    return {
        **forecast.header, **summarize(forecast, paths), "paths_sample": path_values(paths[:SAMPLE_SIZE]), **metadata(now),
    }


async def predict_stream(req):
    now = clock.now()
    forecast = prepare(req, now)
    async for line in stream(forecast, now, delay_seconds()):
        yield line


def baseline(req):
    now = clock.now()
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
        "window_days": BASELINE_DAYS, "last": {"value": last.value, "observed_at": last.observed_at} if last else None,
        "delta_vs_median": last_number - median if last_number is not None and median is not None else None,
        **metadata(now),
    }


def detail_patient_ids():
    """Use S2's detail roster when provided, with a bounded prefix for the P0 interface."""
    roster = getattr(population, "detail_patient_ids", None)
    if roster is not None:
        return roster()
    size = min(config.CONFIG.pop_n, config.CONFIG.detail_n)
    return (ids.patient(i) for i in range(1, size + 1))


def similarity(target, candidate) -> float:
    # Time and age distances saturate at eight weeks and fifteen years.
    distances = []
    for left, right, scale in zip(target, candidate, (8, 15, None, None, 4)):
        if left is None or right is None:
            distances.append(0.5)
        elif scale is None:
            distances.append(float(left != right))
        else:
            distances.append(min(1.0, abs(left - right) / scale))
    return 1 - sum(distances) / len(distances)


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


def peers(req):
    now = clock.now()
    patient = patient_id(req)
    k = integer(req.get("k", 200), 1, 400_000, "同伴数量必须是 1 到 400000 之间的整数。")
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

    def matches():
        for candidate in detail_patient_ids():
            if candidate == patient:
                continue
            data = population.state_of(candidate)
            if not data:
                continue
            profile = (
                weeks_since_surgery(data), number(data.get("age")), data.get("stage"),
                data.get("regimen"), population_level(data),
            )
            yield similarity(target, profile), candidate, profile[0], data

    matched = nsmallest(k, matches(), key=lambda match: (-match[0], match[1]))
    own_pads = observed_number(rows, PAD_POINTS)
    if own_pads is None:
        own_pads = population_measure(data, ("pads", *PAD_POINTS))
    pads = [value for *_, data in matched if (value := population_measure(data, ("pads", *PAD_POINTS))) is not None]
    percentile = None
    if own_pads is not None and pads:
        percentile = round(100 * sum((value > own_pads) + 0.5 * (value == own_pads) for value in pads) / len(pads), 2)
    return {
        "k": k, "match_on": list(MATCH_ON),
        "peers": [
            {"patient": candidate, "similarity": score, "weeks_since_surgery": week,
             "level_path": level_path(candidate, data, now)}
            for score, candidate, week, data in matched[:50]
        ],
        "position": {"percentile": percentile, "of_point": "x_pads"},
        **metadata(now),
    }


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
