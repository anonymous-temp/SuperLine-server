"""The `markov_marker` model family: disease states with a time-varying progression hazard and a tumour marker.

Every number comes from the disease spec. Used today by data/diseases/nsclc_egfr_tki.json."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from math import exp, isfinite, log

import numpy as np

from ._inputs import Fact, RequestError, number

LN2 = log(2)


@dataclass(frozen=True)
class CourseInputs:
    week: float | None            # weeks on treatment
    probs: tuple[float, ...]      # current state probabilities
    marker: float | None          # latest primary marker value
    nadir: float | None
    slope: float | None           # log change per week since the nadir
    hr: float                     # progression hazard multiplier from the marker trend
    marker_fact: Fact | None = field(default=None, compare=False)
    known: bool = True
    missing: tuple[str, ...] = ()

    @property
    def level(self) -> int | None:
        if not self.known:
            return None
        return int(np.argmax(self.probs))

    @property
    def doubling_weeks(self) -> float | None:
        return LN2 / self.slope if self.slope and self.slope > 0 else None

    @property
    def start(self) -> dict:
        result = {
            "week": int(self.week) if self.week is not None else 0,
            "level": self.level,
            "value": round(self.marker, 1) if self.marker is not None else None,
            "probs": [round(p, 4) for p in self.probs] if self.known else None,
        }
        if self.doubling_weeks is not None:
            result["doubling_weeks"] = round(self.doubling_weeks, 1)
        return result


def _series(rows: list[Fact], point: str) -> list[tuple[datetime, float]]:
    return [(fact.observed, value) for fact in rows if fact.point == point and (value := number(fact.value)) is not None
            and value > 0]


def _slope(series: list[tuple[datetime, float]], min_days: int) -> float | None:
    """Least-squares log slope per week over the series from its nadir on."""
    if len(series) < 2:
        return None
    nadir = min(range(len(series)), key=lambda i: (series[i][1], -i))
    tail = series[nadir:]
    if len(tail) < 2 or (tail[-1][0] - tail[0][0]).days < min_days:
        return 0.0 if len(tail) < 2 else None
    t = np.array([(when - tail[0][0]).total_seconds() / 604800 for when, _ in tail])
    y = np.log([value for _, value in tail])
    t -= t.mean()
    return float((t * (y - y.mean())).sum() / (t * t).sum())


def derive(spec, rows: list[Fact], as_of: datetime, data: dict, *, current: bool = True) -> CourseInputs:
    model = spec.model
    rule = model["current_state"]
    upper = spec.outcome.get("upper_normal")
    n_states = len(spec.states)
    response, stable, progression = (spec.state_index(s) for s in ("response", "stable", "progression"))
    series = _series(rows, model["marker_points"]["primary"])

    week = None
    missing = []
    condition = data.get("condition")
    if condition is not None and spec.raw["time_on"]["anchor"] == "treatment_start":
        if not condition.get("regimen"):
            missing.append("当前治疗方案")
        start = condition.get("started_on")
        if not start or date.fromisoformat(start) > as_of.date():
            missing.append("当前治疗的开始日期")
        else:
            week = (as_of.date() - date.fromisoformat(start)).days / 7
    elif series:
        week = max(0.0, (as_of - series[0][0]).total_seconds() / 604800)
    elif current and number(data.get("weeks_on")) is not None:
        week = max(0.0, number(data["weeks_on"]))

    if not series:
        state = data.get("dstate") if current else None
        primary = model["marker_points"]["primary"]
        marker = number(data.get(primary, (data.get("points") or {}).get(primary))) if current else None
        if state is None or state not in range(n_states):
            known = marker is not None
            probs = tuple(1.0 / n_states for _ in range(n_states))
        else:
            known = True
            probs = tuple(float(i == state) for i in range(n_states))
        if not known:
            missing.append(f"一项带日期的 {spec.outcome['zh']} 化验结果")
        return CourseInputs(week, probs, marker, marker, None, 1.0, None, known and not missing, tuple(missing))

    baseline, marker = series[0][1], series[-1][1]
    nadir = min(value for _, value in series)
    slope = _slope(series, rule["min_trend_days"])
    rising = slope is not None and slope > 0 and marker > nadir * (1 + rule["rise_from_nadir"])

    p_progression = 0.0
    if rising and upper:
        p_progression = min(rule["max_progression_probability"],
                            max(0.0, marker / (rule["progression_ratio_upper_normal"] * upper) - 0.5))
    shares = rule["response_share"]
    if rising:
        share = shares["rising"]
    elif marker <= rule["response_drop"] * baseline:
        share = shares["clear"]
    else:
        share = shares["otherwise"]
    probs = [0.0] * n_states
    probs[response] = (1 - p_progression) * share
    probs[stable] = (1 - p_progression) * (1 - share)
    probs[progression] = p_progression

    hazard = model["marker_hazard"]
    hr = 1.0
    if slope is not None and slope > 0:
        doubling = LN2 / slope
        level = min(1.0, marker / upper) if hazard.get("scale_by_upper_normal") and upper else 1.0
        hr = min(hazard["max_hr"],
                 1 + (hazard["hr_at_reference"] - 1) * hazard["reference_doubling_weeks"] / doubling * level)
    fact = next((f for f in reversed(rows) if f.point == model["marker_points"]["primary"]), None)
    return CourseInputs(week, tuple(probs), marker, nadir, slope, hr, fact, not missing, tuple(missing))


def validate_scenario(spec, scenario) -> dict | None:
    if scenario is None:
        return None
    if not isinstance(scenario, dict) or set(scenario) - set(spec.actions):
        raise RequestError("推演情景格式不正确。")
    for key, value in scenario.items():
        action = spec.actions[key]
        if action["kind"] == "choice" and spec.option(key, value) is None:
            raise RequestError(f"{action['zh']}的取值不正确。")
    return dict(scenario)


def _effects(spec, scenario: dict | None) -> tuple[float, float, int]:
    """Progression hazard ratio, adverse-event factor and follow-up interval of a scenario."""
    hr, adverse, follow_up = 1.0, 1.0, None
    for key, action in spec.actions.items():
        value = (scenario or {}).get(key, action.get("default"))
        option = spec.option(key, value) if action["kind"] == "choice" else None
        if option:
            hr *= option.get("progression_hr", 1.0)
            adverse *= option.get("adverse_factor", 1.0)
        if action.get("effect") == "detection":
            follow_up = int(value)
    return hr, adverse, follow_up or 1


def paths(spec, inputs: CourseInputs, scenario: dict | None, weeks: int, size: int,
          rng: np.random.Generator) -> tuple[np.ndarray, np.ndarray]:
    """Weekly marker values (size x weeks+1) and the week the goal is lost (-1 when held)."""
    model = spec.model
    marker_model, progression = model["marker"], model["progression"]
    response, stable, prog = (spec.state_index(s) for s in ("response", "stable", "progression"))
    draws = rng.random((size, 3 + 3 * weeks))
    if not inputs.known:
        return np.full((size, weeks + 1), np.nan), np.full(size, -1, dtype=np.int64)

    cumulative = np.cumsum(inputs.probs)
    state = np.minimum(np.searchsorted(cumulative, draws[:, 0], side="right"), len(inputs.probs) - 1)
    hits = np.where(state == prog, 0, -1).astype(np.int64)

    median_dt = marker_model["progression_doubling_weeks"]["median"]
    if inputs.doubling_weeks is not None:
        w = marker_model["trend_weight"]
        median_dt = exp(w * log(max(1.0, inputs.doubling_weeks)) + (1 - w) * log(median_dt))
    normal = np.sqrt(-2 * np.log1p(-draws[:, 1])) * np.cos(2 * np.pi * draws[:, 2])
    doubling = median_dt * np.exp(marker_model["progression_doubling_weeks"]["sigma"] * normal)
    rise = LN2 / doubling

    hr_action, _, follow_up = _effects(spec, scenario)
    after_detection = marker_model.get("after_detection_factor", 1.0)
    multiplier = {response: progression["state_multiplier"]["response"],
                  stable: progression["state_multiplier"]["stable"]}
    state_hr = np.ones(size)
    shape, scale = progression["shape"], progression["scale_weeks"]
    t0 = inputs.week or 0.0
    mixing = model["mixing"]
    trend = max(0.0, inputs.slope or 0.0) * marker_model["trend_weight"]

    values = np.full((size, weeks + 1), np.nan)
    has_marker = inputs.marker is not None and isfinite(inputs.marker)
    log_marker = np.full(size, log(inputs.marker) if has_marker else 0.0)
    log_nadir = log(inputs.nadir) if has_marker and inputs.nadir else 0.0
    values[:, 0] = inputs.marker if has_marker else np.nan

    for w in range(weeks):
        u = draws[:, 3 + 3 * w]
        z = np.sqrt(-2 * np.log1p(-draws[:, 4 + 3 * w])) * np.cos(2 * np.pi * draws[:, 5 + 3 * w])
        d_hazard = ((t0 + w + 1) / scale) ** shape - ((t0 + w) / scale) ** shape
        state_hr[:] = np.where(state == response, multiplier[response], multiplier[stable])
        p_prog = 1 - np.exp(-inputs.hr * hr_action * state_hr * d_hazard)
        controlled = state != prog
        progressed = controlled & (u < p_prog)
        # The remaining probability mass of the same draw moves between response and stable.
        to_stable = controlled & ~progressed & (state == response) & (u >= 1 - mixing["response_to_stable"])
        to_response = controlled & ~progressed & (state == stable) & (u >= 1 - mixing["stable_to_response"])
        state = np.where(progressed, prog, np.where(to_stable, stable, np.where(to_response, response, state)))
        hits = np.where(progressed & (hits < 0), w + 1, hits)
        if has_marker:
            detected = np.ceil(np.maximum(hits, 1) / follow_up) * follow_up
            slowed = (hits >= 0) & (w + 1 > detected)
            drift = np.where(state == prog, np.where(slowed, rise * after_detection, rise),
                             np.where(state == response, marker_model["response_reversion"] * (log_nadir - log_marker),
                                      marker_model["stable_drift"] + trend))
            log_marker = log_marker + drift + marker_model["noise_sigma"] * z
            values[:, w + 1] = np.exp(log_marker)
    return values, hits


def goal_distribution(spec, hits: np.ndarray, weeks: int, known: bool) -> dict:
    goal = spec.goal
    if not known:
        empty = {key: None for key in ("median", "p25", "p75", "never_within_horizon")}
        return {"definition": goal["zh"], "kind": goal["kind"], "p_by_week": [None] * (weeks + 1),
                "weeks_to_goal": empty, "event_weeks": empty, "headline": None}
    size = len(hits)
    when = np.where(hits >= 0, hits, weeks + 1)
    lost = np.bincount(np.minimum(when, weeks + 1), minlength=weeks + 2).cumsum()[:weeks + 1] / size
    held = 1.0 - lost

    def reached(fraction):
        week = int(lost.searchsorted(fraction))
        return week if week <= weeks else None

    event = {"median": reached(0.5), "p25": reached(0.25), "p75": reached(0.75),
             "never_within_horizon": float(held[-1])}
    value = int(round(100 * float(held[-1])))
    return {
        "definition": goal["zh"], "kind": goal["kind"], "p_by_week": held.tolist(),
        "weeks_to_goal": event, "event_weeks": event,
        "headline": {"value": value, "unit": "percent",
                     "text": goal["headline"]["zh"].format(weeks=weeks, value=value)},
    }


def readouts(spec, inputs: CourseInputs, scenario, weeks: int, hits: np.ndarray) -> dict:
    _, adverse_factor, follow_up = _effects(spec, scenario)
    weekly = spec.model["adverse"]["grade3_weekly"] * adverse_factor
    found = hits[hits > 0]
    delay = None
    if found.size:
        delay = float(np.mean(np.ceil(found / follow_up) * follow_up - found))
    return {
        "p_grade3_adverse": round(1 - exp(-weekly * weeks), 4),
        "follow_up_weeks": follow_up,
        "detection_delay_weeks": round(delay, 2) if delay is not None else None,
        "hazard_ratio_from_marker": round(inputs.hr, 3),
    }


def population_step(spec, states: np.ndarray, weeks_on: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """One week for each person in the cohort, the same hazards as an individual forecast."""
    model = spec.model
    progression, mixing = model["progression"], model["mixing"]
    response, stable, prog = (spec.state_index(s) for s in ("response", "stable", "progression"))
    shape, scale = progression["shape"], progression["scale_weeks"]
    t0 = np.maximum(weeks_on, 0)
    d_hazard = ((t0 + 1) / scale) ** shape - (t0 / scale) ** shape
    multiplier = np.where(states == response, progression["state_multiplier"]["response"],
                          progression["state_multiplier"]["stable"])
    u = rng.random(states.shape)
    assessed = states >= 0
    controlled = assessed & (states != prog)
    progressed = controlled & (u < 1 - np.exp(-multiplier * d_hazard))
    to_stable = controlled & ~progressed & (states == response) & (u >= 1 - mixing["response_to_stable"])
    to_response = controlled & ~progressed & (states == stable) & (u >= 1 - mixing["stable_to_response"])
    return np.where(progressed, prog, np.where(to_stable, stable, np.where(to_response, response, states))).astype(
        states.dtype)
