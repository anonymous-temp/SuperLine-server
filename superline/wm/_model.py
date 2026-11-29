"""Forecasts for any disease spec: batched sample paths, quantile bands and goal distributions."""

import asyncio
import hashlib
import os
from dataclasses import dataclass

import numpy as np

from superline import clock, config

from . import _course, _decay, _spec
from ._inputs import RequestError, integer, patient_id

FAMILIES = {"log_decay": _decay, "markov_marker": _course}
FIRST_BATCH = 40
BATCH_SIZE = 200
SAMPLE_SIZE = 50
BANDS = ("p10", "p25", "p50", "p75", "p90")


def family(spec):
    return FAMILIES[spec.kind]


def model_version(spec=None) -> str:
    specs = (spec,) if spec else _spec.specs()
    return "；".join(f"{s.id} {s.model['version']}" for s in specs)


def metadata(now, spec=None) -> dict:
    return {
        "model": {"name": "placeholder", "version": model_version(spec), "estimate": True},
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
    inputs: object
    spec: object | None
    reason: str | None = None
    message: str | None = None

    @property
    def known(self) -> bool:
        return self.spec is not None and self.inputs is not None and self.inputs.known

    @property
    def header(self) -> dict:
        start = self.inputs.start if self.inputs is not None else {"week": 0, "level": None, "value": None, "pads": None}
        result = {"patient": self.patient, "weeks": self.weeks, "n": self.n, "scenario": self.scenario, "start": start,
                  "disease": self.spec.public if self.spec else None}
        if self.reason:
            result.update(reason=self.reason, message=self.message)
        if self.spec:
            result["scenario_label"] = self.spec.scenario_label(self.scenario)
        return result

    def generator(self) -> np.random.Generator:
        # Common random numbers isolate scenario and ledger effects. A path consumes
        # exactly the same draws regardless of how the stream is partitioned.
        digest = hashlib.blake2b(f"{self.patient}/{self.seed}".encode(), digest_size=16).digest()
        return np.random.default_rng(int.from_bytes(digest, "little"))

    def draw(self, size: int, rng: np.random.Generator) -> tuple[np.ndarray, np.ndarray]:
        if self.spec is None:
            return np.full((size, self.weeks + 1), np.nan), np.full(size, -1, dtype=np.int64)
        return family(self.spec).paths(self.spec, self.inputs, self.scenario, self.weeks, size, rng)

    def paths(self, size: int, rng: np.random.Generator) -> np.ndarray:
        return self.draw(size, rng)[0]


def prepare(req: dict, now, inputs_for) -> Forecast:
    """Validate a request; `inputs_for(patient, now, assume)` returns (spec, inputs) from the ledger."""
    patient = patient_id(req)
    if type(req.get("stream", False)) is not bool:
        raise RequestError("流式选项必须为布尔值。")
    seed = req.get("seed", config.CONFIG.seed)
    if type(seed) is not int:
        raise RequestError("随机种子必须是整数。")
    n = integer(req.get("n", 1000), 1, 2000, "路径条数必须是 1 到 2000 之间的整数。")
    spec, inputs = inputs_for(patient, now, req.get("assume"))
    horizon = spec.horizon if spec else {"default": 16, "max": 52}
    weeks_value = req.get("weeks", horizon["default"])
    weeks = integer(weeks_value, 4, horizon["max"], f"推演周数必须是 4 到 {horizon['max']} 之间的整数。")
    scenario = req.get("scenario")
    if spec is not None:
        scenario = family(spec).validate_scenario(spec, scenario)
    elif scenario is not None and not isinstance(scenario, dict):
        raise RequestError("推演情景格式不正确。")
    return Forecast(patient, weeks, n, scenario, seed, inputs, spec)


def goal_distribution(forecast: Forecast, hits: np.ndarray) -> dict:
    if forecast.spec is None:
        empty = {key: None for key in ("median", "p25", "p75", "never_within_horizon")}
        return {"definition": None, "kind": None, "p_by_week": [None] * (forecast.weeks + 1),
                "weeks_to_goal": empty, "event_weeks": empty, "headline": None}
    return family(forecast.spec).goal_distribution(forecast.spec, hits, forecast.weeks, forecast.known)


def summarize(forecast: Forecast, paths: np.ndarray, hits: np.ndarray) -> dict:
    week = forecast.inputs.start["week"] if forecast.inputs is not None else 0
    finite = np.isfinite(paths)
    if not forecast.known or not finite.any():
        values = [[None] * (forecast.weeks + 1) for _ in BANDS]
    else:
        values = np.round(np.nanquantile(np.where(finite, paths, np.nan), [0.10, 0.25, 0.50, 0.75, 0.90], axis=0),
                          1).tolist()
    result = {
        "quantiles": {"weeks": list(range(week, week + forecast.weeks + 1)), **dict(zip(BANDS, values))},
        "goal": goal_distribution(forecast, hits),
    }
    if forecast.known:
        result["readouts"] = family(forecast.spec).readouts(forecast.spec, forecast.inputs, forecast.scenario,
                                                            forecast.weeks, hits)
    return result


def path_values(paths: np.ndarray) -> list:
    if not np.isfinite(paths[:, 0]).any():
        return [[None] * paths.shape[1] for _ in paths]
    if np.isfinite(paths).all():
        return paths.round(1).tolist()
    return [[None if not np.isfinite(v) else v for v in row] for row in paths.round(1).tolist()]


def hit_values(hits: np.ndarray) -> list:
    return [None if h < 0 else int(h) for h in hits.tolist()]


def delay_seconds() -> float:
    return max(0, int(os.environ.get("SUPERLINE_WM_DELAY_MS", config.CONFIG.wm_delay_ms))) / 1000


async def stream(forecast: Forecast, now, delay: float):
    info = metadata(now, forecast.spec)
    yield {"type": "meta", **forecast.header, **info}

    rng = forecast.generator()
    batches, all_hits = [], []
    offset = 0
    while offset < forecast.n:
        await asyncio.sleep(delay)
        size = min(FIRST_BATCH if offset == 0 else BATCH_SIZE, forecast.n - offset)
        batch, hits = forecast.draw(size, rng)
        batches.append(batch)
        all_hits.append(hits)
        yield {"type": "paths", "from": offset, "paths": path_values(batch), "hits": hit_values(hits), **info}
        offset += size

    yield {"type": "summary", **summarize(forecast, np.concatenate(batches), np.concatenate(all_hits)), **info}
    yield {"type": "end", **info}
