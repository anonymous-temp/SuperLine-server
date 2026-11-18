"""Vectorized recovery paths and population transitions."""

import asyncio
import hashlib
import os
from dataclasses import dataclass
from math import log

import numpy as np

from superline import clock, config

from ._inputs import Inputs, RequestError, current_inputs, integer, patient_id

VERSION = "0.1.0（参数按预期方向设定，未经数据训练）"
GOAL = "连续 7 天每天不超过 1 片垫"
FIRST_BATCH = 40
BATCH_SIZE = 200
SAMPLE_SIZE = 50

# Five-state weekly transition matrix, with adjacent worsening and improvement.
_TRANSITION = np.array([
    [0.955, 0.045, 0, 0, 0],
    [0.16, 0.77, 0.07, 0, 0],
    [0, 0.19, 0.725, 0.085, 0],
    [0, 0, 0.22, 0.68, 0.10],
    [0, 0, 0, 0.24, 0.76],
], dtype=np.float32)
_IMPROVE = np.r_[np.zeros(1, dtype=np.float32), np.diag(_TRANSITION, k=-1)]
_WORSEN = np.r_[np.diag(_TRANSITION, k=1), np.zeros(1, dtype=np.float32)]


def weekly_transition_vec(
    levels: np.ndarray, k: np.ndarray, adh: np.ndarray, rng: np.random.Generator,
) -> np.ndarray:
    """Draw one step for each person, preserving the -1 unassessed sentinel."""
    assessed = levels >= 0
    index = np.maximum(levels, 0)
    recovery = np.clip(k / 0.10, 0.25, 1.8) * (0.65 + 0.60 * np.clip(adh, 0, 1))
    improve = _IMPROVE[index] * recovery
    worsen = _WORSEN[index] / (0.60 + 0.40 * recovery)
    draw = rng.random(levels.shape)
    return levels - (assessed & (draw < improve)) + (assessed & (draw >= 1 - worsen))


def weekly_transition(level: int, k_recovery: float, adherence: float, rng: np.random.Generator) -> int:
    return int(weekly_transition_vec(np.asarray(level), np.asarray(k_recovery), np.asarray(adherence), rng))


def metadata(now) -> dict:
    return {
        "model": {"name": "placeholder", "version": VERSION, "estimate": True},
        "server_time": clock.iso(now),
        "today": now.date().isoformat(),
    }


@dataclass(frozen=True)
class Forecast:
    patient: str
    weeks: int
    n: int
    scenario: dict | None
    seed: int
    inputs: Inputs

    @property
    def header(self) -> dict:
        return {
            "patient": self.patient, "weeks": self.weeks, "n": self.n,
            "scenario": self.scenario, "start": self.inputs.start,
        }

    @property
    def effective_recovery(self) -> float:
        sets = (self.scenario or {}).get("pfmt_sets_per_day", self.inputs.sets)
        return self.inputs.k * (0.6 + 0.15 * sets)

    def generator(self) -> np.random.Generator:
        # Common random numbers isolate scenario and ledger effects. A path consumes
        # exactly the same draws regardless of how the stream is partitioned.
        digest = hashlib.blake2b(f"{self.patient}/{self.seed}".encode(), digest_size=16).digest()
        return np.random.default_rng(int.from_bytes(digest, "little"))

    def paths(self, size: int, rng: np.random.Generator) -> np.ndarray:
        if self.inputs.pads is None:
            return np.full((size, self.weeks + 1), np.nan)

        uniform = rng.random((size, self.weeks, 3))
        normal = np.sqrt(-2 * np.log1p(-uniform[:, :, 0])) * np.cos(2 * np.pi * uniform[:, :, 1])
        # Weekly log-normal noise and an independent 5% chance of a 30% setback.
        log_change = 0.18 * normal + log(1.30) * (uniform[:, :, 2] < 0.05) - self.effective_recovery
        result = np.empty((size, self.weeks + 1))
        result[:, 0] = self.inputs.pads
        result[:, 1:] = self.inputs.pads * np.exp(np.cumsum(log_change, axis=1))
        return result


def prepare(req: dict, now) -> Forecast:
    patient = patient_id(req)
    weeks = integer(req.get("weeks"), 4, 52, "推演周数必须是 4 到 52 之间的整数。")
    n = integer(req.get("n", 1000), 1, 2000, "路径条数必须是 1 到 2000 之间的整数。")
    seed = req.get("seed", config.CONFIG.seed)
    if type(seed) is not int:
        raise RequestError("随机种子必须是整数。")
    if type(req.get("stream", False)) is not bool:
        raise RequestError("流式选项必须为布尔值。")
    scenario = req.get("scenario")
    if scenario is not None:
        if not isinstance(scenario, dict) or set(scenario) - {"pfmt_sets_per_day"}:
            raise RequestError("推演情景格式不正确。")
        if "pfmt_sets_per_day" in scenario:
            integer(scenario["pfmt_sets_per_day"], 0, 6, "每日训练组数必须是 0 到 6 之间的整数。")
        scenario = scenario.copy()
    return Forecast(patient, weeks, n, scenario, seed, current_inputs(patient, now))


def goal_distribution(paths: np.ndarray) -> dict:
    size, columns = paths.shape
    if np.isnan(paths[0, 0]):
        return {
            "definition": GOAL,
            "p_by_week": [None] * columns,
            "weeks_to_goal": {key: None for key in ("median", "p25", "p75", "never_within_horizon")},
        }

    # A projected value represents all seven days of that week. The starting point
    # is a measurement, so the first modeled opportunity to complete a week is 1.
    within_goal = paths[:, 1:] <= 1
    first = np.where(within_goal.any(axis=1), within_goal.argmax(axis=1) + 1, columns)
    cumulative = np.bincount(first, minlength=columns + 1).cumsum()[:columns] / size

    def reached(fraction):
        week = int(cumulative.searchsorted(fraction))
        return week if week < columns else None

    return {
        "definition": GOAL,
        "p_by_week": cumulative.tolist(),
        "weeks_to_goal": {
            "median": reached(0.5), "p25": reached(0.25), "p75": reached(0.75),
            "never_within_horizon": 1.0 - float(cumulative[-1]),
        },
    }


def summarize(forecast: Forecast, paths: np.ndarray) -> dict:
    week = forecast.inputs.start["week"]
    bands = ("p10", "p25", "p50", "p75", "p90")
    if forecast.inputs.pads is None:
        values = [[None] * (forecast.weeks + 1) for _ in bands]
    else:
        values = np.quantile(paths, [0.10, 0.25, 0.50, 0.75, 0.90], axis=0).round(1).tolist()
    return {
        "quantiles": {"weeks": list(range(week, week + forecast.weeks + 1)), **dict(zip(bands, values))},
        "goal": goal_distribution(paths),
    }


def path_values(paths: np.ndarray) -> list:
    if np.isnan(paths[0, 0]):
        return [[None] * paths.shape[1] for _ in paths]
    return paths.round(1).tolist()


def delay_seconds() -> float:
    return max(0, int(os.environ.get("SUPERLINE_WM_DELAY_MS", config.CONFIG.wm_delay_ms))) / 1000


async def stream(forecast: Forecast, now, delay: float):
    info = metadata(now)
    yield {"type": "meta", **forecast.header, **info}

    rng = forecast.generator()
    batches = []
    offset = 0
    while offset < forecast.n:
        await asyncio.sleep(delay)
        size = min(FIRST_BATCH if offset == 0 else BATCH_SIZE, forecast.n - offset)
        batch = forecast.paths(size, rng)
        batches.append(batch)
        yield {"type": "paths", "from": offset, "paths": path_values(batch), **info}
        offset += size

    yield {"type": "summary", **summarize(forecast, np.concatenate(batches)), **info}
    yield {"type": "end", **info}
