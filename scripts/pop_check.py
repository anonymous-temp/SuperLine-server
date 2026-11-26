"""Independently rebuild the portrait and verify the reference coherence rules."""
import argparse
import json
from pathlib import Path

import numpy as np

from superline import points

ROOT = Path(__file__).resolve().parents[1]
SOURCE = json.loads((ROOT / "data/seed/portrait.sample.json").read_text(encoding="utf-8"))
SEED = json.loads((ROOT / "data/seed/cohort.json").read_text(encoding="utf-8"))["patients"]


def has(arrays, point, value):
    code = points.ALL[point].options.index(value)
    return (arrays[f"ever:{point}"][code // 64] >> (code % 64)) % 2 == 1


def present(arrays, point):
    return np.any(arrays[f"ever:{point}"], axis=0)


def portrait_rows(arrays):
    """The rows the portrait describes: other diseases carry the template sentinel 255."""
    keep = arrays["template"] != 255
    if keep.all():
        return arrays
    return {key: value[..., keep] if value.shape[-1:] == keep.shape else value for key, value in arrays.items()}


def latest(arrays, point, value):
    return arrays[point] == points.ALL[point].options.index(value)


def recompute(arrays):
    result = {}
    for row in SOURCE["distributions"]:
        field = row["field"]
        result[field] = {item["value"]: int(has(arrays, field, item["value"]).sum()) for item in row["items"]}
    for row in SOURCE["numericStats"]:
        field = row["field"]
        column = arrays[field]
        values = [int(v) for v in np.rint(column[np.isfinite(column)].astype(np.float64) * 1000)]
        result[field] = {"sum": sum(values) / 1000, "sumsq": sum(v ** 2 for v in values) / 1_000_000, "n": len(values)}
    return result


def compare_portrait(arrays):
    arrays = portrait_rows(arrays)
    n = len(arrays["template"])
    checks = []
    for row in SOURCE["distributions"]:
        field = row["field"]
        if present(arrays, field).sum() * 100 != row["fieldCount"] * n:
            checks.append(f"{field} coverage")
        for item in row["items"]:
            if has(arrays, field, item["value"]).sum() * 100 != item["count"] * n:
                checks.append(f"{field} {item['value']}")
    for row in SOURCE["numericStats"]:
        field = row["field"]
        values = arrays[field]
        values = np.around(values[np.isfinite(values)].astype(np.float64), 3)
        if len(values) * 100 != row["fieldCount"] * n:
            checks.append(f"{field} coverage")
        if len(values) == 0:
            continue
        for key, actual in (("mean", values.mean()), ("median", np.median(values))):
            expected = row[key]
            decimals = len(str(expected).rstrip("0").split(".")[-1]) if "." in str(expected) else 0
            if abs(actual - expected) > .5 * 10 ** (-decimals) + 1e-9:
                checks.append(f"{field} {key} {actual:.6f} vs {expected}")
        sd = row["sd"]
        if sd is not None and (len(values) < 2 or abs(values.std(ddof=1) - sd) > abs(sd) * .05):
            checks.append(f"{field} sd {values.std(ddof=1):.6f} vs {sd}")
    return checks


def rule_masks(a):
    from datetime import date

    leak = np.around(a["point_637"].astype(np.float64), 3)
    grades = np.select((leak < 2, leak < 10, leak <= 50), (0, 1, 2), default=3)
    pad_options = points.ALL["point_638"].options
    expected = np.array([pad_options.index(value) for value in ("正常<2g", "轻度2~10g", "中度 10~50g", "重度>50g")])
    diff = a["point_636"] - a["point_635"]
    metastasis = has(a, "point_156", "转移")
    selected = a["template"]
    shift = a["date_shift"]
    too_late = []
    before_dx = []
    before_surgery = []
    for p in sorted(SEED, key=lambda p: p["id"]):
        days = [(date.fromisoformat(f["observed_at"]).toordinal(), f["point"]) for f in p["facts"]]
        too_late.append(max(d for d, _ in days))
        before_dx.append(min(d for d, key in days if key.startswith("point_")))
        before_surgery.append(min((d for d, key in days if key.startswith("point_") and 627 <= int(key[6:]) <= 741),
                                  default=date.max.toordinal()))
    return {
        "continence only after surgery": ~present(a, "point_627") | has(a, "point_162", "是"),
        "pad-test grade": np.isnan(leak) | (a["point_638"] == expected[grades]),
        "pad-test weights": np.isnan(leak) | np.where(leak > 0, np.abs(diff - leak) < .06,
                                                       (diff > -1.6) & (diff <= .001)),
        "ICIQ frequency and volume": ~latest(a, "point_629", "从不（0分）") | latest(a, "point_630", "不漏尿（0分）"),
        "PFMT days and sets": ~latest(a, "point_716", "0天") | latest(a, "point_717", "0组（未做）"),
        "sub-stage within stage": np.logical_and.reduce([~present(a, key) | has(a, "point_147", stage)
                                                          for key, stage in (("point_351", "II"), ("point_352", "III"), ("point_353", "IV"))]),
        "stage IV is metastatic": ~has(a, "point_147", "IV") | metastasis,
        "metastasis site requires metastasis": ~present(a, "point_107") | metastasis,
        "drug details require treatment": ~present(a, "point_2") | has(a, "point_160", "是"),
        "surgery name requires surgery": ~present(a, "point_182") | has(a, "point_162", "是"),
        "adverse term requires event": ~present(a, "point_215") | has(a, "point_168", "是"),
        "diabetes diagnosis agrees with history": ~(has(a, "point_141", "糖尿病") | has(a, "point_141", "2型糖尿病")) | has(a, "point_567", "有"),
        "observations through portrait cutoff": np.array(too_late)[selected] + shift <= date(2026, 11, 16).toordinal(),
        "portrait observations after diagnosis": np.array(before_dx)[selected] + shift >= a["dx_day"],
        "questionnaire observations after surgery": np.array(before_surgery)[selected] + shift >= a["surgery_day"],
        "drug names carry ingredients": np.logical_and.reduce([
            ~has(a, "point_2", generic) | has(a, "point_3", ingredient) for generic, ingredient in (
                ("瑞维鲁胺片", "瑞维鲁胺"), ("注射用双羟萘酸曲普瑞林", "双羟萘酸曲普瑞林"), ("醋酸戈舍瑞林缓释植入剂", "戈舍瑞林"),
                ("地舒单抗注射液", "地舒单抗"), ("比卡鲁胺片", "比卡鲁胺"), ("注射用醋酸地加瑞克", "地加瑞克"),
                ("阿帕他胺片", "阿帕他胺"), ("达罗他胺片", "达罗他胺"))]),
    }


def rule_totals(arrays):
    arrays = portrait_rows(arrays)
    masks = rule_masks(arrays)
    checks = {key: int(mask.sum()) for key, mask in masks.items()}
    checks["all rules"] = int(np.logical_and.reduce(list(masks.values())).sum())
    return checks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cache", type=Path, nargs="?", default=ROOT / "var/population.npz")
    args = parser.parse_args()
    with np.load(args.cache, allow_pickle=False) as cache:
        arrays = {key: cache[key] for key in cache.files if key.startswith(("ever:", "point_")) or
                  key in {"template", "date_shift", "dx_day", "surgery_day"}}
    arrays = portrait_rows(arrays)
    mismatches = compare_portrait(arrays)
    n = len(arrays["template"])
    print(f"Portrait: {len(mismatches)} differences across 154 points")
    for mismatch in mismatches:
        print(mismatch)
    totals = rule_totals(arrays)
    sample = rule_totals({key: val[..., :min(100, n)] for key, val in arrays.items()})
    for rule, passed in totals.items():
        print(f"{rule}: {passed}/{n} ({passed / n:.3%})")
    return bool(mismatches or any(totals[rule] * min(n, 100) < sample[rule] * n for rule in totals))


if __name__ == "__main__":
    raise SystemExit(main())
