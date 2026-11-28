"""Read-only world-model queries over the ledger and population, for any disease spec."""

from collections import OrderedDict
from copy import deepcopy
from dataclasses import replace
from math import log
from time import monotonic
from weakref import WeakKeyDictionary

import numpy as np

from superline import clock, config, db, ids, points, population, profile
from superline.population.generate import REGIMENS, STAGES

from . import _decay, _spec
from ._inputs import (
    Fact,
    RequestError,
    cutoff,
    integer,
    latest,
    number,
    observed_number,
    observed_value,
    patient_id,
    read_facts,
    snapshot,
    timestamp,
)
from ._model import (
    SAMPLE_SIZE, Forecast, delay_seconds, family, goal_distribution, hit_values, metadata, path_values, prepare,
    stream, summarize,
)

BASELINE_DAYS = 90
COMPARISON_WEEKS = 52
COMPARISON_PATHS = 1000
PEERS_TTL = 60
PEERS_CACHE_LIMIT = 128
_peer_caches = WeakKeyDictionary()


# --- patient context --------------------------------------------------------------------------------

def cohort(patient: str) -> dict:
    """The patient's population row, or {} for a real patient outside the synthetic cohort."""
    try:
        return population.state_of(patient)
    except ValueError:
        return {}


def disease_for(rows: list[Fact], data: dict):
    """Ledger facts name the disease first; the cohort profile only when the ledger names none."""
    spec = _spec.identify({fact.point for fact in rows if fact.source_kind != "sim"})
    if spec is not None:
        return spec
    if data.get("disease"):
        return _spec.get(data["disease"])
    return _spec.identify({fact.point for fact in rows} | (data.get("points") or {}).keys())


def model_time(patient):
    record = profile.get(patient)
    if record.get("condition") or record.get("forecast_spec") or ids.patient_num(patient) > config.CONFIG.pop_n:
        return clock.real.now()
    return clock.now()


def patient_spec(patient, visible, data):
    record = profile.get(patient)
    selected = (record.get("condition") or {}).get("spec_id") or record.get("forecast_spec")
    if selected:
        return _spec.get(selected) if selected != "other" else None
    if ids.patient_num(patient) > config.CONFIG.pop_n:
        # Clinical model selection for a real account requires an explicit care profile.
        return None
    return disease_for(visible, data)


def hypothetical(rows: list[Fact], assume, now) -> list[Fact]:
    if assume is None:
        return rows
    if not isinstance(assume, list) or len(assume) > 20:
        raise RequestError("假设事实格式不正确。")
    extra = []
    next_id = max((fact.id for fact in rows), default=0)
    for item in assume:
        if not isinstance(item, dict):
            raise RequestError("假设事实格式不正确。")
        extra.append(_checked_fact(item, next_id + len(extra) + 1, now))
    return [*rows, *extra]


def _checked_fact(candidate: dict, fact_id: int, now) -> Fact:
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
    return Fact(fact_id, point, value, observed_at, observed, now)


def context(patient, as_of, *, history=False, current=True, assume=None, omit=None, now=None, data=None):
    rows = hypothetical(read_facts(patient, history=history), assume, now or as_of)
    visible = snapshot(rows, as_of, omit=omit)
    data = cohort(patient) if data is None else data
    spec = patient_spec(patient, visible, data)
    if condition := profile.value(patient, "condition"):
        data = {"condition": condition}
    inputs = family(spec).derive(spec, visible, as_of, data, current=current) if spec else None
    return spec, inputs, visible, data, rows


def input_gaps(patient, spec, inputs):
    if spec is None:
        condition = profile.value(patient, "condition")
        if condition and condition["spec_id"] == "other":
            return "unavailable", "目前不支持这个病种的推演或比较。"
        return "condition", "还缺你的病种记录。"
    if inputs.missing:
        return "missing_input", "还缺" + "、".join(inputs.missing) + "。"
    return None, None


def inputs_for(patient, now, assume=None):
    spec, inputs, *_ = context(patient, now, assume=assume, now=now)
    return spec, inputs


# --- state -----------------------------------------------------------------------------------------

def _drivers(spec, rows):
    if spec is None:
        return []
    if spec.kind == "log_decay":
        groups = [_decay.measure(spec, name) for name in ("pads", "leak", "sets", "anchor", "age")]
    else:
        markers = spec.model["marker_points"]
        groups = [(markers["primary"],), *((p,) for p in markers["secondary"]), ("x_age",)]
    return [fact.public for keys in groups if (fact := latest(rows, keys)) is not None]


def state(req, *, now=None):
    now = now or model_time(patient_id(req))
    patient = patient_id(req)
    as_of = cutoff(req["as_of"], now) if "as_of" in req else now
    current = as_of == now
    spec, inputs, rows, _, _ = context(patient, as_of, history=not current, current=current)
    result = {"patient": patient, "as_of": clock.iso(as_of), "disease": spec.public if spec else None,
              "drivers": _drivers(spec, rows), **metadata(now, spec)}
    code, message = input_gaps(patient, spec, inputs)
    if code:
        result.update(reason=code, message=message, insufficient=True)
    if spec is None:
        return {**result, "level": None, "level_probs": None}
    if spec.kind == "log_decay":
        n_states = len(spec.states)
        return {**result, "level": inputs.level,
                "level_probs": [float(inputs.level == level) for level in range(n_states)] if inputs.known else None,
                "k_recovery": {"mean": inputs.k, "lo": inputs.k * 0.75, "hi": inputs.k * 1.25},
                "adherence": {"mean": inputs.adherence, "lo": max(0.0, inputs.adherence - 0.15),
                              "hi": min(1.0, inputs.adherence + 0.15)}}
    return {**result, "level": inputs.level, "level_probs": list(inputs.probs) if inputs.known else None,
            "weeks_on": round(inputs.week, 1) if inputs.week is not None else None,
            "marker": {"point": spec.model["marker_points"]["primary"], "value": inputs.marker, "nadir": inputs.nadir,
                       "slope_per_week": round(inputs.slope, 4) if inputs.slope is not None else None,
                       "doubling_weeks": round(inputs.doubling_weeks, 1) if inputs.doubling_weeks else None},
            "hazard_ratio": round(inputs.hr, 3), "insufficient": not inputs.known}


# --- predict ---------------------------------------------------------------------------------------

def _prepare(req, now):
    forecast = prepare(req, now, inputs_for)
    code, message = input_gaps(forecast.patient, forecast.spec, forecast.inputs)
    return replace(forecast, reason=code, message=message)


def predict(req, *, now=None):
    now = now or model_time(patient_id(req))
    forecast = _prepare(req, now)
    paths, hits = forecast.draw(forecast.n, forecast.generator())
    return {**forecast.header, **summarize(forecast, paths, hits), "paths_sample": path_values(paths[:SAMPLE_SIZE]),
            "hits_sample": hit_values(hits[:SAMPLE_SIZE]), **metadata(now, forecast.spec)}


async def predict_stream(req, *, now=None):
    now = now or model_time(patient_id(req))
    forecast = _prepare(req, now)
    async for line in stream(forecast, now, delay_seconds()):
        yield line


def prepare_stream(req, now):
    return _prepare(req, now)


# --- baseline --------------------------------------------------------------------------------------

def baseline(req, *, now=None):
    now = now or model_time(patient_id(req))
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


# --- peers -----------------------------------------------------------------------------------------

def level_path(patient: str, data: dict, now, spec=None) -> list:
    path = data.get("level_path")
    if path is not None and len(path):
        return [int(level) if level is not None and level in range(5) else None for level in path]
    spec = spec or _spec.identify((), data.get("disease")) or _spec.identify((data.get("points") or {}).keys())
    if spec is None or spec.kind != "log_decay":
        return []
    pad_points, leak_points = _decay.measure(spec, "pads"), _decay.measure(spec, "leak")
    rows = snapshot(read_facts(patient, relevant=frozenset((*pad_points, *leak_points))), now)
    pad_count, leak, levels = None, None, []
    for fact in rows:
        if fact.point in pad_points:
            pad_count = number(fact.value)
        else:
            leak = number(fact.value)
        level = points.continence_level(pad_count, leak)
        if level is not None and (not levels or levels[-1] != level):
            levels.append(level)

    level = _decay.population_level(spec, data)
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


def _candidate_profiles(pop, patient, day, spec):
    roster = np.asarray(population.detail_patient_ids(), dtype="U7")
    match_on = spec.raw["peers"]["match_on"]
    if not len(roster):
        return roster, tuple(np.empty(0) for _ in match_on), np.empty(0)
    indexes = np.fromiter((ids.patient_num(p) - 1 for p in roster), dtype=np.intp, count=len(roster))
    keep = (roster != patient) & (indexes >= 0) & (indexes < pop.n)
    roster, indexes = roster[keep], indexes[keep]
    arrays = pop.arrays
    if "disease" in arrays:
        same = (arrays["disease"][indexes] == spec.code) & ~arrays["live"][indexes]
        roster, indexes = roster[same], indexes[same]

    pad_points, leak_points = _decay.measure(spec, "pads"), _decay.measure(spec, "leak")
    surgery = arrays["surgery_day"][indexes]
    weeks = np.where(surgery != 0, np.maximum(0, (day.toordinal() - surgery) / 30.4375 * 365.25 / 84), np.nan)
    age = arrays["age"][indexes]
    stage = np.asarray((*STAGES, None), dtype=object)[arrays["stage"][indexes]]
    regimen = np.asarray((*REGIMENS, None), dtype=object)[arrays["regimen"][indexes]]
    pads = _measurements(arrays, indexes, pad_points)
    levels = arrays["level"][indexes].astype(np.float64)
    unknown = (levels < 0) | (levels > 4)
    if unknown.any():
        leak = _measurements(arrays, indexes[unknown], leak_points)
        pad = pads[unknown]
        pad_level = np.where(np.isnan(pad), -1, np.searchsorted([0, 1, 2, 4], pad, side="left"))
        leak_level = np.where(np.isnan(leak), -1, np.searchsorted([np.nextafter(2., 0.), 10, 20, 50], leak, side="left"))
        fallback = np.maximum(pad_level, leak_level)
        levels[unknown] = np.where(fallback < 0, np.nan, fallback)
    return roster, (weeks, age, stage, regimen, levels), pads


def _peer_scores(target, profiles, scales):
    total = np.zeros(len(profiles[0]))
    correction = np.zeros_like(total)
    for left, right, scale in zip(target, profiles, scales):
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
    return 1 - (total + correction) / len(target)


def peers(req, *, refresh_after=PEERS_TTL, now=None):
    now = now or model_time(patient_id(req))
    patient = patient_id(req)
    k = integer(req.get("k", 200), 1, 400_000, "同伴数量必须是 1 到 400000 之间的整数。")
    pop = population.get_state()
    with pop.lock:
        cache = _peer_caches.setdefault(pop, OrderedDict())
        conn = db.connect()
        last_fact = conn.execute("SELECT max(id) FROM facts WHERE patient=? AND status='active'", (patient,)).fetchone()[0]
        selection = tuple(row[0] for row in conn.execute(
            "SELECT value_json FROM patient_profile WHERE patient=? AND key IN ('condition', 'forecast_spec') ORDER BY key",
            (patient,),
        ))
        key = (patient, now.date(), k, last_fact, selection, pop.external_revision)
        stamp = monotonic()
        cached = cache.get(key)
        if cached is None or stamp - cached[0] >= refresh_after:
            cached = cache[key] = stamp, _compute_peers(pop, patient, k, now)
        cache.move_to_end(key)
        if len(cache) > PEERS_CACHE_LIMIT:
            cache.popitem(last=False)
    spec = _spec.get(cached[1]["disease"]) if cached[1].get("disease") else None
    return {**deepcopy(cached[1]), **metadata(now, spec)}


def _compute_peers(pop, patient, k, now):
    spec, inputs, rows, data, _ = context(patient, now)
    code, message = input_gaps(patient, spec, inputs)
    if spec is None or (code and (not data or "condition" in data)):
        return {"k": k, "disease": spec.id if spec else None, "match_on": [], "peers": [],
                "position": {"percentile": None, "of_point": None}, "insufficient": True,
                "reason": code, "message": message}
    if spec.kind == "markov_marker":
        return {"disease": spec.id, **_course_peers(pop, patient, k, now, spec, inputs, rows, data)}
    return {"disease": spec.id, **_decay_peers(pop, patient, k, now, spec, inputs, rows, data)}


def _decay_peers(pop, patient, k, now, spec, inputs, rows, data):
    rule = spec.raw["peers"]
    age = observed_number(rows, _decay.measure(spec, "age"))
    stage, regimen = data.get("stage"), data.get("regimen")
    target = (
        inputs.week, age if age is not None else number(data.get("age")),
        stage if stage is not None else observed_value(rows, ("point_147",)),
        regimen if regimen is not None else observed_value(rows, ("point_3",)), inputs.level,
    )
    candidates, profiles, pads = _candidate_profiles(pop, patient, now.date(), spec)
    scores = _peer_scores(target, profiles, rule["scales"])
    matched = np.lexsort((candidates, -scores))[:k]
    weeks = profiles[0]
    pad_points = _decay.measure(spec, "pads")
    own_pads = observed_number(rows, pad_points)
    if own_pads is None:
        own_pads = _decay.population_measure(data, ("pads", *pad_points))
    pads = pads[matched]
    pads = pads[np.isfinite(pads)]
    percentile = None
    if own_pads is not None and pads.size:
        ahead = np.count_nonzero(pads > own_pads)
        tied = np.count_nonzero(pads == own_pads)
        percentile = round(100 * (ahead + 0.5 * tied) / pads.size, 2)
    result = []
    for index in matched[:50]:
        candidate = str(candidates[index])
        result.append({
            "patient": candidate, "similarity": float(scores[index]),
            "weeks_since_surgery": number(weeks[index]),
            "level_path": level_path(candidate, population.state_of(candidate), now),
        })
    return {"k": k, "match_on": list(rule["match_on"]), "peers": result,
            "position": {"percentile": percentile, "of_point": rule["of_point"]}}


def _course_peers(pop, patient, k, now, spec, inputs, rows, data):
    """Nearest cohort members with the same disease, each with a per-feature distance computed in code."""
    rule = spec.raw["peers"]
    arrays = pop.arrays
    marker = spec.model["marker_points"]["primary"]
    with pop.lock:
        member = np.flatnonzero((arrays["disease"] == spec.code) & ~arrays["live"])
        own = pop.index_or_none(patient)
        if own is not None:
            member = member[member != own]
        day = now.date().toordinal()
        weeks_on = np.where(arrays["tx_day"][member] > 0, (day - arrays["tx_day"][member]) / 7, np.nan)
        age = arrays["age"][member].astype(np.float64)
        state_codes = arrays[spec.state_field][member].astype(np.float64)
        values = arrays[marker][member].astype(np.float64)
    marker_log = np.where(values > 0, np.log(np.maximum(values, 1e-9)), np.nan)
    own_age = observed_number(rows, ("x_age",))
    if own_age is None:
        own_age = number(data.get("age"))
    target = {
        "weeks_on": inputs.week, "age": own_age, "state": inputs.level if inputs.known else None,
        "marker_log": log(inputs.marker) if inputs.marker else None,
    }
    profiles = {"weeks_on": weeks_on, "age": age, "state": state_codes, "marker_log": marker_log}
    distances = {}
    for name, scale in zip(rule["match_on"], rule["scales"]):
        left, right = target[name], profiles[name]
        if left is None:
            distances[name] = np.full(member.size, 0.5)
        elif scale is None:
            distances[name] = np.where(np.isnan(right), 0.5, (right != left).astype(np.float64))
        else:
            distances[name] = np.where(np.isnan(right), 0.5, np.minimum(1.0, np.abs(right - left) / scale))
    total = sum(distances.values())
    scores = 1 - total / len(distances)
    order = np.lexsort((member, -scores))[:k]
    shown = order[:50]
    paths = _state_paths(pop, [ids.patient(int(member[i]) + 1) for i in shown], spec)
    result = []
    for i in shown:
        candidate = ids.patient(int(member[i]) + 1)
        explain = {}
        for name in rule["match_on"]:
            peer_value = profiles[name][i]
            explain[name] = {
                "self": _plain(target[name], name, spec), "peer": _plain(None if np.isnan(peer_value) else peer_value, name, spec),
                "distance": round(float(distances[name][i]), 3),
            }
        result.append({"patient": candidate, "similarity": round(float(scores[i]), 4),
                       "weeks_on": None if np.isnan(weeks_on[i]) else round(float(weeks_on[i]), 1),
                       "state": spec.states[int(state_codes[i])]["id"] if state_codes[i] >= 0 else None,
                       "level_path": paths.get(candidate) or ([int(state_codes[i])] if state_codes[i] >= 0 else []),
                       "explain": explain})
    chosen = values[order]
    chosen = chosen[np.isfinite(chosen)]
    percentile = None
    if inputs.marker is not None and chosen.size:
        ahead = np.count_nonzero(chosen > inputs.marker)
        tied = np.count_nonzero(chosen == inputs.marker)
        percentile = round(100 * (ahead + 0.5 * tied) / chosen.size, 2)
    states = state_codes[order]
    share = {s["id"]: round(float(np.mean(states == i)), 4) for i, s in enumerate(spec.states)} if order.size else {}
    return {"k": k, "match_on": list(rule["match_on"]), "peers": result, "state_share": share,
            "position": {"percentile": percentile, "of_point": rule["of_point"]}}


def _plain(value, name, spec):
    if value is None:
        return None
    if name == "state":
        return spec.states[int(value)]["id"]
    if name == "marker_log":
        return round(float(np.exp(value)), 1)
    return round(float(value), 1)


def _state_paths(pop, patients, spec):
    if not patients:
        return {}
    marks = ",".join("?" * len(patients))
    rows = pop.conn.execute(
        f"SELECT patient, old, new FROM transitions WHERE field=? AND patient IN ({marks}) ORDER BY rowid",
        (spec.state_field, *patients))
    paths = {}
    for patient, old, new in rows:
        trail = paths.setdefault(patient, [])
        for value in (int(old), int(new)):
            if value >= 0 and (not trail or trail[-1] != value):
                trail.append(value)
    return paths


# --- impact and attribution ------------------------------------------------------------------------

def _measure(spec, patient, inputs, scenario=None):
    """One comparable number per forecast: the median week to a reach goal, or % still holding a keep goal."""
    weeks = min(COMPARISON_WEEKS, spec.horizon["max"])
    forecast = Forecast(patient, weeks, COMPARISON_PATHS, scenario, config.CONFIG.seed, inputs, spec)
    _, hits = forecast.draw(forecast.n, forecast.generator())
    goal = goal_distribution(forecast, hits)
    if spec.goal["kind"] == "reach":
        return goal["weeks_to_goal"]["median"]
    return goal["headline"]["value"] if goal["headline"] else None


def _measure_name(spec):
    return "weeks_to_goal_median" if spec.goal["kind"] == "reach" else "p_goal_held_percent"


def _features(spec, inputs):
    if spec.kind == "log_decay":
        return [("pads", inputs.start["pads"]), ("level", inputs.level), ("k_recovery", inputs.k),
                ("adherence", inputs.adherence)]
    return [("marker", inputs.marker), ("level", inputs.level),
            ("level_probs", [round(p, 4) for p in inputs.probs]),
            ("doubling_weeks", round(inputs.doubling_weeks, 1) if inputs.doubling_weeks else None),
            ("hazard_ratio", round(inputs.hr, 3)), ("weeks_on", round(inputs.week, 1) if inputs.week is not None else None)]


def impact(req):
    patient = patient_id(req)
    now = model_time(patient)
    candidate = req.get("fact")
    scenario = req.get("scenario")
    if candidate is None and scenario is None:
        raise RequestError("请提供要比较的事实或做法。")
    if candidate is not None and not isinstance(candidate, dict):
        raise RequestError("请提供要比较的事实。")
    spec, before, *_ = context(patient, now)
    if candidate is not None:
        after_spec, after, *_ = context(patient, now, assume=[candidate], now=now)
    else:
        after_spec, after = spec, before
    if spec is None and after_spec is None:
        return {"changed": [], "forecast_shift": {"weeks_to_goal_median": [None, None]}, "insufficient": True,
                **metadata(now)}
    spec_for = after_spec or spec
    if scenario is not None:
        scenario = family(spec_for).validate_scenario(spec_for, scenario)
    name = _measure_name(spec_for)
    before_value = _measure(spec, patient, before) if spec and before else None
    after_value = _measure(after_spec, patient, after, scenario) if after_spec and after else None
    changed = []
    if spec is after_spec and before is not None and after is not None:
        changed = [{"what": what, "before": a, "after": b}
                   for (what, a), (_, b) in zip(_features(spec, before), _features(spec, after)) if a != b]
    shift = {name: [before_value, after_value]}
    if name != "weeks_to_goal_median":
        shift["weeks_to_goal_median"] = [None, None]
    return {"changed": changed, "forecast_shift": shift, "disease": spec_for.id,
            "scenario_label": spec_for.scenario_label(scenario), **metadata(now, spec_for)}


def attribution(req):
    patient = patient_id(req)
    now = model_time(patient)
    before_ts = cutoff(req.get("before_ts"), now)
    after_ts = cutoff(req.get("after_ts"), now)
    if before_ts > after_ts:
        raise RequestError("起始时间不能晚于结束时间。")

    rows = read_facts(patient, history=True)
    data = cohort(patient)
    before_rows, after_rows = snapshot(rows, before_ts), snapshot(rows, after_ts)
    spec = patient_spec(patient, after_rows, data)
    if spec is None:
        return {"delta": {"weeks_to_goal_median": None}, "contributions": [], "insufficient": True, **metadata(now)}
    if condition := profile.value(patient, "condition"):
        data = {"condition": condition}
    derive = family(spec).derive
    before = derive(spec, before_rows, before_ts, data, current=before_ts == now)
    after = derive(spec, after_rows, after_ts, data, current=after_ts == now)
    before_value, after_value = _measure(spec, patient, before), _measure(spec, patient, after)
    delta = None if before_value is None or after_value is None else after_value - before_value
    name = _measure_name(spec)

    before_ids = {fact.id for fact in before_rows}
    effects = []
    if after_value is not None:
        values = {after: after_value}
        for fact in after_rows:
            if fact.id in before_ids:
                continue
            inputs = derive(spec, snapshot(rows, after_ts, omit=fact.id), after_ts, data, current=after_ts == now)
            if inputs not in values:
                values[inputs] = _measure(spec, patient, inputs)
            without = values[inputs]
            if without is not None and without != after_value:
                effects.append((abs(without - after_value), fact))
    total = sum(effect for effect, _ in effects)
    contributions = [
        {"fact_id": fact.id, "point": fact.point, "share": effect / total}
        for effect, fact in sorted(effects, key=lambda item: (-item[0], item[1].id))
    ]
    result_delta = {name: delta}
    if name != "weeks_to_goal_median":
        result_delta["weeks_to_goal_median"] = None
    return {"delta": result_delta, "contributions": contributions, "disease": spec.id, **metadata(now, spec)}
