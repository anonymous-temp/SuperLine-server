"""Materialize an independently selected set of dated courses in the shared ledger."""
import json
from datetime import date

import numpy as np

from superline import clock, db, ids, points
from .generate import VERSION, array_day, cohort_facts, iso_day, number, portrait_source

DRUG_POINTS = {"point_" + str(i) for i in (2, 3, 4, 53, 55, 56, 144, 145, 397, 381, 488, 490, 570, 160, 602, 603)}
FOLLOWUP_END = array_day(portrait_source()["updatedAt"])


def course_facts(arrays, index):
    """A short marker history for a member of a non-portrait disease, ending at his current values."""
    from superline.wm import specs

    spec = specs.by_code(int(arrays["disease"][index]))
    start = int(arrays["tx_day"][index])
    if spec is None or spec.kind != "markov_marker" or not start:
        return
    primary = spec.model["marker_points"]["primary"]
    current = number(arrays[primary][index])
    end = min(FOLLOWUP_END, max(start + 14, FOLLOWUP_END - 3))
    yield "x_age", float(arrays["age"][index]), iso_day(start)
    if current is None:
        return
    state = spec.states[int(arrays["dstate"][index])]["id"] if arrays["dstate"][index] >= 0 else None
    # Response falls from a higher start, progression rises from a lower nadir, stable stays level.
    first = {"response": current * 4.0, "stable": current * 1.2, "progression": current / 2.5}.get(state, current)
    middle = {"response": current * 1.1, "stable": current, "progression": current / 1.6}.get(state, current)
    for day, value in ((start, first), ((start + end) // 2, middle), (end, current)):
        yield primary, round(float(value), 1), iso_day(day)
    for point in spec.model["marker_points"]["secondary"]:
        value = number(arrays[point][index]) if point in arrays else None
        if value is not None:
            yield point, value, iso_day(end)


def dated_facts(arrays, index):
    if arrays["template"][index] == 255:
        yield from course_facts(arrays, index)
        return
    template = cohort_facts()[arrays["template"][index]]
    shift = int(arrays["date_shift"][index])
    dx = int(arrays["dx_day"][index])
    surgery = int(arrays["surgery_day"][index])
    drug = int(arrays["drug_day"][index])
    for key, history in template.items():
        if key not in points.ALL:
            continue
        for offset, fact in enumerate(history):
            value = fact["value"]
            if offset == len(history) - 1 and points.ALL[key].kind == "number":
                value = number(arrays[key][index])
            dated = date.fromisoformat(fact["observed_at"]).toordinal() + shift
            dated = max(dx, dated)
            if key in DRUG_POINTS and drug:
                dated = max(drug, dated)
            if key.startswith("point_") and 627 <= int(key[6:]) <= 741 and surgery:
                dated = max(surgery + 1, dated)
            yield key, value, iso_day(min(dated, FOLLOWUP_END))
    for key in ("x_pads", "x_leak_g"):
        value = number(arrays[key][index])
        if surgery and value is not None:
            related = template.get("point_639" if key == "x_pads" else "point_637", template.get("point_643", []))
            if related:
                day = date.fromisoformat(related[-1]["observed_at"]).toordinal() + shift
                yield key, value, iso_day(max(surgery + 1, day))


def seed_details(arrays, count, seed, conn):
    size = len(arrays["template"])
    count = max(0, min(count, 50_000, size - 100))
    identity = f"{VERSION}:{seed}:{size}:{count}"
    marker = "population.detail"
    saved = conn.execute("SELECT value FROM meta WHERE key=?", (marker,)).fetchone()
    if saved and saved[0] == identity:
        return
    indexes = np.sort(np.random.default_rng(seed).choice(max(0, size - 100), count, replace=False) + 100)
    stamp = clock.iso()

    def rows():
        for index in indexes:
            patient = ids.patient(int(index) + 1)
            for point, value, observed in dated_facts(arrays, index):
                yield patient, point, json.dumps(value, ensure_ascii=False), observed, stamp, "population.detail"

    with db.tx(conn):
        conn.execute("DELETE FROM facts WHERE source_kind='sim' AND source_ref='population.detail'")
        conn.executemany(
            """INSERT INTO facts(patient, point, value_json, observed_at, recorded_at, source_kind, source_ref)
               VALUES (?, ?, ?, ?, ?, 'sim', ?)""",
            rows(),
        )
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (marker, identity))
