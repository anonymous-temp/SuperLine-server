"""Vectorized three-valued criteria evaluation."""
from time import perf_counter

import numpy as np

from superline import clock, ids
from .generate import OPTIONS, REGIMENS, STAGES, has_option


def prescreen(state, criteria):
    start = perf_counter()
    condition = criteria.get("condition")
    if not condition:
        return {"eligible": 0, "uncertain": state.n, "patients_sample": [],
                "unknown_fields": {"condition": state.n} if state.n else {},
                "ms": (perf_counter() - start) * 1000}

    a = state.arrays
    failed = np.zeros(state.n, dtype=bool)
    unknown = {}
    if condition != "prostate_cancer":
        failed[:] = True

    def assess(field, valid, missing):
        failed[:] |= ~valid & ~missing
        previous = unknown.get(field)
        unknown[field] = missing.copy() if previous is None else previous | missing

    if "stage_in" in criteria:
        stages = [STAGES.index(value) for value in criteria["stage_in"] if value in STAGES]
        assess("stage", np.isin(a["stage"], stages), a["stage"] < 0)
    for key, field in (("metastatic", "metastatic"), ("prior_prostatectomy", "prostatectomy"), ("on_adt", "on_adt")):
        if key in criteria:
            assess(key, a[field] == criteria[key], a[field] < 0)
    if "regimen_any" in criteria:
        regimen = np.zeros(state.n, dtype=bool)
        for value in criteria["regimen_any"]:
            if value in REGIMENS:
                regimen |= a["regimen"] == REGIMENS.index(value)
            if value in OPTIONS["point_3"]:
                regimen |= has_option(a, "point_3", value, prefix="")
            if value in OPTIONS["point_2"]:
                regimen |= has_option(a, "point_2", value, prefix="")
            if str(value).lower() == "adt":
                regimen |= a["on_adt"] == 1
            if str(value).lower() == "arpi":
                regimen |= a["regimen"] == 2
        assess("regimen", regimen, a["regimen"] < 0)
    for key, minimum in (("age", "age_min"), ("months_since_surgery", "months_since_surgery_min")):
        maximum = f"{key}_max"
        if minimum not in criteria and maximum not in criteria:
            continue
        if key == "age":
            values, missing = a["age"], a["age"] < 0
        else:
            surgery = a["surgery_day"]
            values = np.maximum(clock.today().toordinal() - surgery, 0) / 30.4375
            missing = (surgery == 0) & (a["prostatectomy"] != 0)
            failed[:] |= a["prostatectomy"] == 0
        if minimum in criteria:
            assess(key, values >= criteria[minimum], missing)
        if maximum in criteria:
            assess(key, values <= criteria[maximum], missing)
    if "ecog_max" in criteria:
        assess("ecog", a["ecog"] <= criteria["ecog_max"], a["ecog"] < 0)
    if criteria.get("exclude_diabetes"):
        assess("diabetes", a["diabetes"] == 0, a["diabetes"] < 0)
    maybe = np.logical_or.reduce(list(unknown.values())) if unknown else np.zeros(state.n, dtype=bool)
    possible = ~failed
    matches = np.flatnonzero(possible & ~maybe)
    return {"eligible": len(matches), "uncertain": int(np.count_nonzero(possible & maybe)),
            "patients_sample": [ids.patient(int(index) + 1) for index in matches[:200]],
            "unknown_fields": {name: count for name, mask in unknown.items()
                               if (count := int(np.count_nonzero(possible & mask)))},
            "ms": (perf_counter() - start) * 1000}
