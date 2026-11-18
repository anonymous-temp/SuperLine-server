"""Deterministic, joint cohort expansion and a versioned baseline cache."""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import date
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np

from superline import ids, points

VERSION = 3
SCALE = 1000
CHOICES = {key: point for key, point in points.ALL.items() if point.kind == "choice"}
OPTIONS = {key: {value: i for i, value in enumerate(point.options)} for key, point in CHOICES.items()}
CURRENT = frozenset(f"point_{i}" for i in (629, 630, 638, 643, 646, 716))
NUMERIC = tuple(key for key, point in points.ALL.items() if point.kind == "number")
DEPTS = ("泌尿外科", "肿瘤内科", "放疗科", "内分泌科", "全科", "康复科", "检验科", "影像科")
TITLES = ("住院医师", "主治医师", "副主任医师", "主任医师")
STAGES = ("I", "II", "III", "IV")
REGIMENS = ("无用药", "雄激素剥夺治疗", "二代 AR 抑制剂", "其他")
ADT = ("双羟萘酸曲普瑞林", "戈舍瑞林", "地加瑞克", "亮丙瑞林", "曲普瑞林")
AR = ("瑞维鲁胺", "阿帕他胺", "达罗他胺", "恩扎卢胺")
PAD_COUNTS = (0, 1, 2, 3, 5)
LEAK_AMOUNTS = (0, 5, 15, 30, 55)


@lru_cache(maxsize=1)
def portrait_source():
    return json.loads((points.SEED / "portrait.sample.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def cohort():
    seed = json.loads((points.SEED / "cohort.json").read_text(encoding="utf-8"))
    return sorted(seed["patients"], key=lambda row: int(row["id"][1:]))


def fact_groups(row):
    grouped = defaultdict(list)
    for fact in row["facts"]:
        grouped[fact["point"]].append(fact)
    for history in grouped.values():
        history.sort(key=lambda f: (f["observed_at"], f["value"]))
    return grouped


@lru_cache(maxsize=1)
def cohort_facts():
    return [fact_groups(row) for row in cohort()]


def bit_position(code):
    word, offset = divmod(code, 64)
    return word, 1 << offset


def word_dtype(n):
    return next(dtype for bits, dtype in ((8, np.uint8), (16, np.uint16), (32, np.uint32), (64, np.uint64))
                if n <= bits)


def has_option(arrays, key, option, prefix="ever", index=slice(None)):
    word, bit = bit_position(OPTIONS[key][option])
    return (arrays[f"{prefix}:{key}" if prefix else key][word, index] & bit) != 0


def number(value):
    return None if np.isnan(value) else round(float(value), 3)


def array_day(value):
    return date.fromisoformat(value[:10]).toordinal() if value else 0


def iso_day(value):
    return date.fromordinal(int(value)).isoformat() if value else None


def scaled(value):
    return round(value * SCALE)


def _choice(arrays, key, point, templates, source):
    n_words = (len(point.options) + 63) // 64
    history = np.zeros((n_words, 100), dtype=word_dtype(min(len(point.options), 64)))
    codes = np.full(100, -1, dtype=np.int16)
    for i, facts in enumerate(templates):
        for fact in facts.get(key, ()):
            code = OPTIONS[key][fact["value"]]
            word, bit = bit_position(code)
            history[word, i] |= bit
            codes[i] = code
    arrays[f"ever:{key}"] = history[:, source]
    if point.multiple:
        arrays[key] = history[:, source]
    else:
        arrays[key] = codes[source]


def _calibrate_numeric(key, values, baseline):
    # Raising equal-sized low and high tails preserves the mean and the median.
    stat = next((stat for stat in portrait_source()["numericStats"] if stat["field"] == key), None)
    if not stat or not stat["sd"] or len(values) <= 100:
        return
    present = values[np.isfinite(values)]
    if len(present) < 2 or np.std(present, dtype=np.float64, ddof=1) >= stat["sd"] * 0.95:
        return
    if key == "point_631":
        # This score is bounded by 0 and 10 and should remain an integer.
        gap = stat["sd"] ** 2 * (len(present) - 1) - np.var(present, dtype=np.float64) * len(present)
        for lo, step in ((2, 2), (1, 1)):
            low = np.flatnonzero(values[100:] == lo) + 100
            high = np.flatnonzero((values[100:] >= 4) & (values[100:] <= 10 - step)) + 100
            high = high[np.argsort(values[high], kind="stable")[::-1]]
            size = min(len(low), len(high))
            gains = np.cumsum(2 * step * (values[high[:size]] - lo + step), dtype=np.float64)
            used = min(size, int(np.searchsorted(gains, gap)) + 1)
            values[low[:used]] -= step
            values[high[:used]] += step
            if used and gains[used - 1] >= gap:
                break
            if used:
                gap -= gains[used - 1]
        return
    lo, hi = float(np.nanmin(baseline)), float(np.nanmax(baseline))
    low = np.flatnonzero(values[100:] == lo) + 100
    high = np.flatnonzero(values[100:] == hi) + 100
    size = min(len(low), len(high))
    if not size:
        return
    gap = hi - lo
    variance_gap = stat["sd"] ** 2 * (len(present) - 1) - np.var(present, dtype=np.float64) * len(present)
    step = (np.sqrt(gap * gap + 2 * variance_gap / size) - gap) / 2
    values[low[:size]] -= round(min(step, lo), 3)
    values[high[:size]] += round(min(step, lo), 3)


def refresh_traits(arrays, index):
    stage = arrays["point_147"][index]
    stage_codes = np.array([STAGES.index(value) for value in CHOICES["point_147"].options] + [-1])
    arrays["stage"][index] = stage_codes[stage]
    ecog_codes = np.array([int(value) for value in CHOICES["point_158"].options] + [-1])
    arrays["ecog"][index] = ecog_codes[arrays["point_158"][index]]
    positive = has_option(arrays, "point_156", "转移", prefix="", index=index)
    negative = has_option(arrays, "point_156", "无", prefix="", index=index)
    arrays["metastatic"][index] = np.where(positive, 1, np.where(negative, 0, -1))
    surgery_no = has_option(arrays, "point_162", "否", index=index)
    radical = np.zeros_like(surgery_no, dtype=bool)
    for value in CHOICES["point_182"].options:
        if "前列腺" in value and ("根治" in value or "切除" in value and "激光" not in value):
            radical |= has_option(arrays, "point_182", value, index=index)
    arrays["prostatectomy"][index] = np.where(radical, 1, np.where(surgery_no, 0, -1))
    diabetes = arrays["point_567"][index]
    diagnosed = (has_option(arrays, "point_141", "糖尿病", index=index) |
                 has_option(arrays, "point_141", "2型糖尿病", index=index))
    arrays["diabetes"][index] = np.where(diagnosed, 1, np.where(diabetes < 0, -1, diabetes == OPTIONS["point_567"]["有"]))
    on_drug = arrays["point_160"][index]
    stopped = on_drug == OPTIONS["point_160"]["否"]
    constituents = np.where(stopped, 0, arrays["point_3"][0, index])

    def ingredient_mask(options):
        mask = sum(1 << OPTIONS["point_3"][opt] for opt in options)
        return (constituents & mask) != 0

    adt, ar = ingredient_mask(ADT), ingredient_mask(AR)
    drug_known = stopped | (constituents != 0)
    arrays["on_adt"][index] = np.where(adt, 1, np.where(drug_known, 0, -1))
    arrays["regimen"][index] = np.where(ar, 2, np.where(adt, 1, np.where(constituents != 0, 3,
                                                    np.where(drug_known, 0, -1))))


def training_days(codes):
    days = np.array([int(value[0]) for value in CHOICES["point_716"].options] + [-1])
    return days[codes]


def generate(n, doctors, seed):
    if not 1 <= n <= 999_999 or not 1 <= doctors <= 999_999:
        raise ValueError("Population and doctor counts must fit six-digit identifiers.")
    rng = np.random.default_rng(seed)
    full, remainder = divmod(n, 100)
    rest = np.concatenate((np.tile(np.arange(100), max(0, full - 1)),
                           rng.choice(100, remainder, replace=False)))
    rng.shuffle(rest)
    source = np.concatenate((np.arange(min(100, n)), rest)) if n >= 100 else np.arange(n)
    templates = cohort_facts()
    arrays = {"template": source.astype(np.uint8)}
    for key, point in CHOICES.items():
        _choice(arrays, key, point, templates, source)
    for key in NUMERIC:
        baseline = np.array([facts[key][-1]["value"] if key in facts else np.nan for facts in templates], dtype=np.float32)
        values = baseline[source]
        _calibrate_numeric(key, values, baseline)
        arrays[key] = values

    shifts = rng.integers(-90, 1, n, dtype=np.int16)
    shifts[:100] = 0
    arrays["date_shift"] = shifts
    for key, column in (("dx", "dx_day"), ("surgery", "surgery_day"), ("drug_start", "drug_day")):
        baseline = np.array([array_day(row["timeline"][key]) for row in cohort()], dtype=np.int32)[source]
        arrays[column] = np.where(baseline > 0, baseline + shifts, 0)
    # Preserve the original timeline; synthetic courses place adjuvant medication after surgery.
    drug_postop = (arrays["drug_day"][100:] > 0) & (arrays["surgery_day"][100:] > 0)
    drug_dates = arrays["drug_day"][100:]
    drug_dates[drug_postop] = np.maximum(drug_dates[drug_postop], arrays["surgery_day"][100:][drug_postop] + 1)

    arrays["age"] = arrays["x_age"].astype(np.int16)
    for key in ("stage", "metastatic", "prostatectomy", "ecog", "diabetes", "on_adt", "regimen"):
        arrays[key] = np.full(n, -1, dtype=np.int8)
    refresh_traits(arrays, slice(None))
    arrays["baseline_glucose"] = arrays["point_409"].copy()
    arrays["live"] = np.arange(n) == ids.patient_num(ids.ZHOU) - 1

    pads = arrays["point_639"].copy()
    epic_pads = np.array([int(value[0]) if value[0].isdigit() else 0 for value in CHOICES["point_643"].options] + [-1])
    fallback = epic_pads[arrays["point_643"]]
    select = np.isnan(pads) & (fallback >= 0)
    pads[select] = fallback[select]
    leaks = arrays["point_637"].copy()
    pads_level = np.searchsorted([0, 1, 2, 4], pads, side="left")
    leak_level = np.searchsorted([np.nextafter(2., 0.), 10, 20, 50], leaks, side="left")
    arrays["level"] = np.maximum(np.where(np.isnan(pads), -1, pads_level),
                                 np.where(np.isnan(leaks), -1, leak_level)).astype(np.int8)
    arrays["x_pads"], arrays["x_leak_g"] = pads, leaks
    arrays["adherence"] = np.clip((training_days(arrays["point_716"]) + 1) / 8
                                  + rng.uniform(0.08, 0.12, n), 0, 1).astype(np.float32)
    arrays["k_recovery"] = np.clip(0.07 + arrays["adherence"] * 0.12 - np.maximum(arrays["level"], 0) * 0.008
                                   + rng.normal(0, 0.015, n), 0.015, 0.23).astype(np.float32)
    arrays["engagement"] = (0.65 + arrays["adherence"] * 0.55 + rng.uniform(0, 0.45, n)).astype(np.float32)
    arrays["engagement"] /= arrays["engagement"].mean(dtype=np.float64)
    arrays["doctor"] = rng.integers(0, doctors, n, dtype=np.int32)
    arrays["doctor_dept"] = rng.choice(len(DEPTS), doctors, p=(.34, .19, .12, .08, .08, .08, .06, .05)).astype(np.uint8)
    arrays["doctor_title"] = rng.choice(len(TITLES), doctors, p=(.34, .30, .22, .14)).astype(np.uint8)
    arrays["doctor_load"] = np.bincount(arrays["doctor"], minlength=doctors).astype(np.int32)

    for key in ("checkin_day", "visit_due", "lab_due", "injection_next", "glucose_since", "missed_since", "overdue_since"):
        arrays[key] = np.zeros(n, dtype=np.int32)
    baseline_day = array_day(portrait_source()["updatedAt"])
    arrays["checkin_day"][arrays["surgery_day"] > 0] = baseline_day
    arrays["visit_due"] = (baseline_day + rng.integers(1, 85, n)).astype(np.int32)
    arrays["injection_cycle"] = np.zeros(n, dtype=np.int16)
    arrays["injection_drug"] = np.full(n, -1, dtype=np.int16)
    for code, drug in enumerate(CHOICES["point_2"].options):
        if "注射" not in drug and "植入" not in drug and "微球" not in drug:
            continue
        chosen = ((arrays["injection_drug"] < 0) & (arrays["drug_day"] > 0)
                  & has_option(arrays, "point_2", drug))
        cycle = np.full(n, 28, dtype=np.int16)
        for days in (21, 30, 84):
            cycle[has_option(arrays, "point_56", f"每{days}日1次")] = days
        arrays["injection_cycle"][chosen] = cycle[chosen]
        arrays["injection_drug"][chosen] = code
        since = baseline_day - arrays["drug_day"][chosen]
        arrays["injection_next"][chosen] = arrays["drug_day"][chosen] + (since // cycle[chosen] + 1) * cycle[chosen]
    return arrays


def load_or_generate(path: Path, n, doctors, seed):
    identity = [VERSION, n, doctors, seed]
    if path.is_file():
        try:
            with np.load(path, allow_pickle=False) as cache:
                if cache["identity"].tolist() == identity:
                    return {key: cache[key] for key in cache.files if key != "identity"}
        except (OSError, ValueError, KeyError):
            pass
    arrays = generate(n, doctors, seed)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix=".npz", delete=False) as handle:
        temp = Path(handle.name)
    try:
        np.savez_compressed(temp, identity=identity, **arrays)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    return arrays
