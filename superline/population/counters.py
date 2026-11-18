"""Incremental longitudinal and current-value counters."""
from collections import Counter

import numpy as np

from .generate import CHOICES, CURRENT, SCALE, has_option, portrait_source

# Internal moments are integer milli-units and square milli-units.
MOMENTS = {"sum": SCALE, "sumsq": SCALE ** 2, "n": 1}


class Counters:
    def __init__(self, arrays):
        source = portrait_source()
        self.options = {}
        self.fields = {}
        self.moments = {}
        self.current = {key: Counter() for key in sorted(CURRENT)}
        for row in source["distributions"]:
            key = row["field"]
            self.fields[key] = int(np.count_nonzero(np.any(arrays[f"ever:{key}"], axis=0)))
            self.options[key] = Counter({
                item["value"]: int(np.count_nonzero(has_option(arrays, key, item["value"])))
                for item in row["items"]
            })
        for row in source["numericStats"]:
            key = row["field"]
            values = arrays[key]
            values = np.rint(values[np.isfinite(values)].astype(np.float64) * SCALE).astype(np.int64)
            largest = int(np.abs(values).max(initial=0))
            if largest ** 2 * len(values) <= np.iinfo(np.int64).max:
                squares = int(np.dot(values, values))
            else:
                distinct, weights = np.unique(values, return_counts=True)
                squares = sum(int(value) ** 2 * int(weight) for value, weight in zip(distinct, weights))
            self.moments[key] = Counter(sum=int(values.sum()), sumsq=squares, n=len(values))
        for key in self.current:
            counts = np.bincount(arrays[key] + 1, minlength=len(CHOICES[key].options) + 1)
            self.current[key].update({opt: int(n) for opt, n in zip(CHOICES[key].options, counts[1:])})
        self.levels = np.bincount(np.where(arrays["level"] < 0, 5, arrays["level"]), minlength=6).tolist()

    def counts(self):
        return {**{key: dict(options) for key, options in self.options.items()},
                **{key: {m: stats[m] / divisor if divisor != 1 else stats[m] for m, divisor in MOMENTS.items()}
                   for key, stats in self.moments.items()}}

    def portrait(self, arrays, time):
        source = portrait_source()
        distributions = []
        for row in source["distributions"]:
            key = row["field"]
            distributions.append({**row, "fieldCount": self.fields[key],
                                  "items": [{"value": opt, "count": n} for opt, n in self.options[key].items()]})
        numeric = []
        for row in source["numericStats"]:
            key = row["field"]
            total, squares, n = (self.moments[key][m] for m in MOMENTS)
            values = arrays[key]
            values = np.rint(values[np.isfinite(values)].astype(np.float64) * SCALE)
            numeric.append({
                **row, "fieldCount": n,
                "mean": total / n / SCALE if n else None,
                "median": float(np.median(values)) / SCALE if n else None,
                "sd": (((n * squares - total ** 2) / (n * (n - 1))) ** .5 / SCALE
                       if n > 1 and (row["sd"] is not None or n * squares != total ** 2) else None),
            })
        return {"updatedAt": time[:19].replace("T", " "), "totalPatients": len(arrays["level"]),
                "distributions": distributions, "numericStats": numeric}
