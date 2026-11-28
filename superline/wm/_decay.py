"""The `log_decay` model family: a recovering measure with log-normal weekly noise and a five-state
population transition matrix. Every number comes from the disease spec (data/diseases/prostate_post_rp.json)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from math import exp, log
from statistics import fmean

import numpy as np

from superline import ledger, points

from ._inputs import Fact, RequestError, daily_values, integer, latest, number, observed_number


def measure(spec, name: str) -> tuple[str, ...]:
    return tuple(spec.model["measure_points"][name])


def relevant(spec) -> frozenset:
    return frozenset(p for names in spec.model["measure_points"].values() for p in names)


class Transition:
    """The spec's weekly level matrix, with adjacent improvement and worsening modulated per person."""

    def __init__(self, spec):
        rule = spec.model["transition"]
        matrix = np.asarray(rule["matrix"], dtype=np.float32)
        self.improve = np.r_[np.zeros(1, dtype=np.float32), np.diag(matrix, k=-1)]
        self.worsen = np.r_[np.diag(matrix, k=1), np.zeros(1, dtype=np.float32)]
        self.recovery = rule["recovery"]
        self.damping = rule["worsen_damping"]

    def step(self, levels, k, adh, rng):
        """Draw one step for each person, preserving the -1 unassessed sentinel."""
        r = self.recovery
        assessed = levels >= 0
        index = np.maximum(levels, 0)
        recovery = np.clip(k / r["k_ref"], *r["bounds"]) * (r["adherence_base"] + r["adherence_gain"] * np.clip(adh, 0, 1))
        improve = self.improve[index] * recovery
        worsen = self.worsen[index] / (self.damping["base"] + self.damping["per_recovery"] * recovery)
        draw = rng.random(levels.shape)
        return levels - (assessed & (draw < improve)) + (assessed & (draw >= 1 - worsen))


@dataclass(frozen=True)
class DecayInputs:
    week: float | None
    level: int | None
    pads: float | None
    k: float
    adherence: float
    sets: float
    leak_fact: Fact | None = field(default=None, compare=False)

    @property
    def known(self) -> bool:
        return self.pads is not None

    @property
    def missing(self) -> tuple[str, ...]:
        return () if self.known else ("一天的用垫片数或一次 1 小时漏尿量记录",)

    @property
    def start(self) -> dict:
        value = round(self.pads, 1) if self.pads is not None else None
        result = {"week": int(self.week) if self.week is not None else 0, "level": self.level,
                  "value": value, "pads": value}
        if self.leak_fact and self.leak_fact.source_kind in ledger.SOURCE_LABELS:
            result["lab_input"] = self.leak_fact.public
        return result


def weeks_since_surgery(data: dict) -> float | None:
    weeks = number(data.get("weeks_since_surgery"))
    if weeks is not None:
        return max(0.0, weeks)
    months = number(data.get("months_since_surgery"))
    return max(0.0, months * 365.25 / 84) if months is not None else None


def population_measure(data: dict, names: tuple[str, ...]) -> float | None:
    point_values = data.get("points") or data.get("values") or {}
    for name in names:
        value = number(data.get(name, point_values.get(name)))
        if value is not None:
            return value
    return None


def population_level(spec, data: dict) -> int | None:
    level = number(data.get("level"))
    if level in range(len(spec.states)):
        return int(level)
    return points.continence_level(population_measure(data, ("pads", *measure(spec, "pads"))),
                                   population_measure(data, ("leak_g", *measure(spec, "leak"))))


def personal_recovery(spec, rows, as_of, week, age):
    rule = spec.model["personal"]
    recent_pads = daily_values(rows, measure(spec, "pads"), as_of, rule["window_days"])
    recent_sets = daily_values(rows, measure(spec, "sets"), as_of, rule["window_days"])
    full = rule["sets_for_full_adherence"]
    sets = sum(v for d, v in recent_sets.items() if (as_of.date() - d).days < 7) / 7
    adherence = min(1.0, sets / full)

    # Shrink the recent log trend toward a prior that slows with age and time since the anchor event.
    prior_rule = rule["prior"]
    prior = prior_rule["k"] * exp(-prior_rule["age_slope"] * ((age if age is not None else prior_rule["age_ref"])
                                                              - prior_rule["age_ref"])) / (1 + prior_rule["week_slope"] * (week or 0))
    days = [(d - as_of.date()).days for d in recent_pads]
    log_pads = [log(max(0.0, pads) + 0.25) for pads in recent_pads.values()]
    mean_day = fmean(days)
    centered = [day - mean_day for day in days]
    slope = sum(t * y for t, y in zip(centered, log_pads)) / sum(t * t for t in centered)
    past_adherence = min(1.0, sum(recent_sets.values()) / (rule["window_days"] * full))
    training = rule["trend_training"]
    # Remove the modeled contribution of training before applying a future scenario.
    trend = max(0.0, -7 * slope) / (training["base"] + training["per_adherence"] * past_adherence)
    weight = rule["trend_weight"]
    lo, hi = rule["k_bounds"]
    return min(hi, max(lo, (1 - weight) * prior + weight * trend)), adherence, sets


def derive(spec, rows: list[Fact], as_of: datetime, data: dict, *, current: bool = True) -> DecayInputs:
    pad_points, leak_points = measure(spec, "pads"), measure(spec, "leak")
    pad_count = observed_number(rows, pad_points)
    leak = observed_number(rows, leak_points)
    has_ledger_measurement = pad_count is not None or leak is not None
    anchor = latest(rows, measure(spec, "anchor"))
    week = (as_of.date() - anchor.observed.date()).days / 7 if anchor else None
    rule = spec.model["personal"]
    recent = daily_values(rows, pad_points, as_of, rule["window_days"])

    if len(recent) >= rule["min_recent_values"]:
        # The person's own recent records carry their recovery rate.
        age = observed_number(rows, measure(spec, "age"))
        if age is None:
            age = number(data.get("age"))
        k, adherence, sets = personal_recovery(spec, rows, as_of, week, age)
        last_week = list(daily_values(rows, pad_points, as_of, 7).values())
        if last_week:
            weights = [0.75 ** i for i in reversed(range(len(last_week)))]
            expected = sum(w * value for w, value in zip(weights, last_week)) / sum(weights)
        else:
            expected = pad_count
    else:
        defaults = spec.model["population_defaults"]
        k_from_population = number(data.get("k_recovery"))
        adh_from_population = number(data.get("adherence"))
        k = max(0.0, k_from_population) if k_from_population is not None else defaults["k_recovery"]
        adherence = min(1.0, max(0.0, adh_from_population)) if adh_from_population is not None else defaults["adherence"]
        sets = rule["sets_for_full_adherence"] * adherence
        if week is None and current:
            week = weeks_since_surgery(data)
        if current:
            if pad_count is None:
                pad_count = population_measure(data, ("pads", *pad_points))
            if leak is None:
                leak = population_measure(data, ("leak_g", *leak_points))
        expected = pad_count

    level = points.continence_level(pad_count, leak)
    if not has_ledger_measurement and current:
        level = population_level(spec, data)
    if expected is None and level is not None:
        expected = spec.model["pads_by_level"][level]
    if expected is not None:
        expected = max(0.0, expected)
    return DecayInputs(week, level, expected, k, adherence, sets, latest(rows, leak_points))


def validate_scenario(spec, scenario) -> dict | None:
    if scenario is None:
        return None
    if not isinstance(scenario, dict) or set(scenario) - set(spec.actions):
        raise RequestError("推演情景格式不正确。")
    for key, value in scenario.items():
        action = spec.actions[key]
        lo, hi = action["range"]
        integer(value, lo, hi, f"{action['zh']}必须是 {lo} 到 {hi} 之间的整数。")
    return dict(scenario)


def effective_recovery(spec, inputs: DecayInputs, scenario: dict | None) -> float:
    rule = spec.model["individual"]["effective_recovery"]
    sets = (scenario or {}).get("pfmt_sets_per_day", inputs.sets) if spec.actions else inputs.sets
    return inputs.k * (rule["base"] + rule["per_set"] * sets)


def paths(spec, inputs: DecayInputs, scenario, weeks: int, size: int, rng) -> tuple[np.ndarray, np.ndarray]:
    if inputs.pads is None:
        rng.random((size, weeks, 3))
        return np.full((size, weeks + 1), np.nan), np.full(size, -1, dtype=np.int64)
    rule = spec.model["individual"]
    uniform = rng.random((size, weeks, 3))
    normal = np.sqrt(-2 * np.log1p(-uniform[:, :, 0])) * np.cos(2 * np.pi * uniform[:, :, 1])
    # Weekly log-normal noise and an independent chance of a setback.
    log_change = (rule["sigma"] * normal + log(rule["setback_factor"]) * (uniform[:, :, 2] < rule["setback_probability"])
                  - effective_recovery(spec, inputs, scenario))
    result = np.empty((size, weeks + 1))
    result[:, 0] = inputs.pads
    result[:, 1:] = inputs.pads * np.exp(np.cumsum(log_change, axis=1))
    # A projected value represents all seven days of that week, so week 1 is the first chance.
    within = result[:, 1:] <= spec.goal["threshold"]
    hits = np.where(within.any(axis=1), within.argmax(axis=1) + 1, -1)
    return result, hits


def goal_distribution(spec, hits: np.ndarray, weeks: int, known: bool) -> dict:
    goal = spec.goal
    columns = weeks + 1
    if not known:
        empty = {key: None for key in ("median", "p25", "p75", "never_within_horizon")}
        return {"definition": goal["zh"], "kind": goal["kind"], "p_by_week": [None] * columns,
                "weeks_to_goal": empty, "event_weeks": empty, "headline": None}
    size = hits.size
    first = np.where(hits >= 0, hits, columns)
    cumulative = np.bincount(first, minlength=columns + 1).cumsum()[:columns] / size

    def reached(fraction):
        week = int(cumulative.searchsorted(fraction))
        return week if week < columns else None

    event = {"median": reached(0.5), "p25": reached(0.25), "p75": reached(0.75),
             "never_within_horizon": 1.0 - float(cumulative[-1])}
    words = goal["headline"]
    median = event["median"]
    text = words["zh"].format(value=median) if median is not None else words["none_zh"].format(weeks=weeks)
    return {"definition": goal["zh"], "kind": goal["kind"], "p_by_week": cumulative.tolist(),
            "weeks_to_goal": event, "event_weeks": event,
            "headline": {"value": median, "unit": "week", "text": text}}


def readouts(spec, inputs, scenario, weeks, hits) -> dict:
    return {"effective_recovery": round(effective_recovery(spec, inputs, scenario), 4)}
