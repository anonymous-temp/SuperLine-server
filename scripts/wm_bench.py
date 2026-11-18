"""Measure complete placeholder forecasts and a 400,000-person weekly step."""

from statistics import median
from time import perf_counter
from unittest.mock import patch

import numpy as np

from superline import ledger, population, wm


def benchmark_predict() -> float:
    request = {"patient": "P000044", "weeks": 52, "n": 1000, "seed": 561}
    patient_state = {
        "weeks_since_surgery": 12, "level": 2, "pads": 2.1, "k_recovery": 0.08, "adherence": 0.25,
    }
    timings = []
    with patch.object(population, "state_of", return_value=patient_state), patch.object(ledger, "facts", return_value=[]):
        wm.predict(request)
        for _ in range(21):
            started = perf_counter()
            result = wm.predict(request)
            timings.append(1000 * (perf_counter() - started))
        assert len(result["quantiles"]["weeks"]) == request["weeks"] + 1
        assert len(result["paths_sample"]) == 50

    middle = median(timings)
    print(f"predict 1,000 paths x 52 weeks: median {middle:.2f} ms, p95 {np.percentile(timings, 95):.2f} ms (21 runs)")
    return middle


def benchmark_transition() -> tuple[float, np.ndarray]:
    rng = np.random.default_rng(30)
    count = 400_000
    levels = (np.arange(count) % 5).astype(np.int8)
    k = rng.uniform(0.03, 0.22, size=count).astype(np.float32)
    adherence = rng.uniform(0.0, 1.0, size=count).astype(np.float32)

    started = perf_counter()
    levels = wm.weekly_transition_vec(levels, k, adherence, rng)
    elapsed = 1000 * (perf_counter() - started)
    for _ in range(51):
        levels = wm.weekly_transition_vec(levels, k, adherence, rng)

    histogram = np.bincount(levels, minlength=5)
    print(f"weekly_transition_vec 400,000 patients: {elapsed:.2f} ms")
    print(f"week 52 population by level (0-4): {histogram.tolist()}")
    return elapsed, histogram


if __name__ == "__main__":
    prediction_ms = benchmark_predict()
    transition_ms, histogram = benchmark_transition()
    raise SystemExit(int(prediction_ms >= 30 or transition_ms >= 50 or histogram.min() == 0))
