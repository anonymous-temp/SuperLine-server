"""Build the full population and run a paced 1,000 events/s reconciliation soak."""
import argparse
import gc
import resource
import time
from datetime import timedelta
from pathlib import Path

import numpy as np

if __package__:
    from .pop_check import compare_portrait, recompute, rule_totals
else:
    from pop_check import compare_portrait, recompute, rule_totals
from superline import bus, clock, db
from superline.population.generate import load_or_generate
from superline.population.state import Population

ROOT = Path(__file__).resolve().parents[1]


def peak_rss_mib():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def main():
    from superline.population.layout import binary
    from superline.population.prescreen import prescreen

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minutes", type=float, default=10)
    parser.add_argument("--home", type=Path, default=ROOT / "var")
    args = parser.parse_args()
    if args.minutes <= 0:
        parser.error("--minutes must be positive")
    cache = args.home / "population.npz"
    if cache.exists():
        print(f"Cache exists at {cache}, measuring load and validation", flush=True)
    clock.init("2026-11-18T08:00:00+08:00")
    started = time.perf_counter()
    arrays = load_or_generate(cache, 400_000, 300_000, 20261118)
    print(f"Population: 400000 + 300000, {time.perf_counter() - started:.3f} s, "
          f"array bytes={sum(x.nbytes for x in arrays.values())}, cache bytes={cache.stat().st_size}, "
          f"peak RSS={peak_rss_mib():.1f} MiB", flush=True)
    assert compare_portrait(arrays) == []
    print(f"Coherence: {rule_totals(arrays)['all rules']}/400000; portrait differences=0/154", flush=True)
    db_path = args.home / "population-soak.db"
    if db_path.exists():
        parser.error("soak database must be new; specify another --home")
    state = Population(arrays, db.connect(db_path))
    for _ in range(3):
        result = prescreen(state, {"condition": "prostate_cancer", "stage_in": ["II", "III"], "metastatic": False,
                                  "on_adt": True, "age_min": 55, "ecog_max": 1, "exclude_diabetes": True})
        assert result["ms"] < 5000, result
        print(f"Prescreen: {result['ms']:.3f} ms, eligible={result['eligible']}, uncertain={result['uncertain']}", flush=True)
    started = time.perf_counter()
    overview = binary(state, "level", None)
    assert len(overview) == 16 + 80_000 * 20
    print(f"Overview: {len(overview)} bytes, {(time.perf_counter() - started) * 1000:.3f} ms", flush=True)
    initial = state.counters.counts()
    engine = state.engine
    sim_start = clock.now()
    clock.set_rate(432)
    expected = round(args.minutes * 60 * 1000)
    received = 0

    def on_event(event):
        nonlocal received
        received += 1

    unsubscribe = bus.subscribe(on_event)
    samples = []
    started = time.monotonic()
    loops = (expected + 99) // 100
    for tick in range(loops):
        target = started + (tick + 1) / 10
        remaining = target - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)
        count = min(100, expected - tick * 100)
        indexes = engine.sample(count)
        # Preserve the number of emitted events while excluding live patients.
        while np.any(live := arrays["live"][indexes]):
            indexes[live] = engine.sample(int(live.sum()))
        at = sim_start + timedelta(seconds=tick * 43.2)
        with state.transaction():
            engine.ordinary(indexes, engine.rng.random(count), [at] * count)
        state.stream.flush()
        batch = state.stream.history[-1]
        for key, delta in batch["counts"].items():
            for metric, amount in delta.items():
                initial[key][metric] = initial[key].get(metric, 0) + amount
        if (tick + 1) % 600 == 0:
            gc.collect()
            samples.append(peak_rss_mib())
            print(f"Minute {(tick + 1) // 600}: events={received}, peak RSS={samples[-1]:.1f} MiB", flush=True)

    elapsed = time.monotonic() - started
    independent = recompute(arrays)
    assert received == expected, (received, expected)
    assert initial == independent, [key for key in initial if initial[key] != independent[key]]
    assert state.counters.counts() == independent
    if len(samples) >= 4:
        assert max(samples[2:]) - samples[1] < 24, samples
    print(f"Soak: {received} events in {elapsed:.3f} s ({received / elapsed:.1f}/s); batch and full counters match exactly; "
          f"peak RSS={peak_rss_mib():.1f} MiB", flush=True)
    unsubscribe()
    state.close()
    db.close_all()


if __name__ == "__main__":
    main()
