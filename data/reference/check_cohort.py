"""Independent check of the synthetic cohort: recompute the portrait from cohort.json and compare it with the
sample, then test per-patient coherence rules. Shares no code with the generator.

    python check_cohort.py <portrait.json> [cohort.json]
"""
import json
import os
import statistics
import sys

portrait = json.load(open(sys.argv[1], encoding="utf-8"))
path = sys.argv[2] if len(sys.argv) > 2 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "cohort", "cohort.json")
cohort = json.load(open(path, encoding="utf-8"))
patients = cohort["patients"]


def dec_of(st):
    out = 0
    for k in ("mean", "sd", "median"):
        if st.get(k) is not None and "." in repr(st[k]) and not repr(st[k]).endswith(".0"):
            out = max(out, len(repr(st[k]).split(".")[1]))
    return out


values = {}  # point -> patient -> list of (date, value)
for p in patients:
    for f in p["facts"]:
        values.setdefault(f["point"], {}).setdefault(p["id"], []).append((f["observed_at"], f["value"]))

bad = []
for d in portrait["distributions"]:
    per = values.get(d["field"], {})
    counts = {}
    for vs in per.values():
        for v in {v for _, v in vs}:
            counts[v] = counts.get(v, 0) + 1
    if len(per) != d["fieldCount"] or counts != {i["value"]: i["count"] for i in d["items"]}:
        bad.append(d["field"])
for s in portrait["numericStats"]:
    per = values.get(s["field"], {})
    latest = [max(vs)[1] for vs in per.values()]
    dec = dec_of(s)
    ok = len(latest) == s["fieldCount"] and round(statistics.fmean(latest), dec) == round(s["mean"], dec) and round(statistics.median(latest), dec) == round(s["median"], dec)
    if s["sd"] is not None:
        ok = ok and round(statistics.stdev(latest), dec) == round(s["sd"], dec)
    if not ok:
        bad.append(s["field"])
print(f"portrait points reproduced: {len(portrait['distributions']) + len(portrait['numericStats']) - len(bad)} of "
      f"{len(portrait['distributions']) + len(portrait['numericStats'])}; differing: {bad}")


def last(p, n):
    vs = values.get(f"point_{n}", {}).get(p["id"])
    return max(vs)[1] if vs else None


def ever(p, n):
    return {v for _, v in values.get(f"point_{n}", {}).get(p["id"], [])}


rules = {
    "continence scale only after surgery": lambda p: not ever(p, 627) or "是" in ever(p, 162),
    "pad-test grade matches the grams": lambda p: last(p, 637) is None or last(p, 638) == (
        "正常<2g" if last(p, 637) < 2 else "轻度2~10g" if last(p, 637) < 10 else "中度 10~50g" if last(p, 637) <= 50 else "重度>50g"),
    "pad weight after = before + leak (or a touch lighter when dry)": lambda p: last(p, 637) is None or (
        abs(last(p, 636) - last(p, 635) - last(p, 637)) < 0.06 if last(p, 637) > 0 else -1.6 < last(p, 636) - last(p, 635) <= 0.001),
    "ICIQ 'never leaks' goes with 'no leak' amount": lambda p: last(p, 629) != "从不（0分）" or last(p, 630) == "不漏尿（0分）",
    "zero training days goes with zero sets": lambda p: last(p, 716) != "0天" or last(p, 717) == "0组（未做）",
    "sub-stage belongs to the stage": lambda p: all(not ever(p, n) or s in ever(p, 147) for n, s in ((351, "II"), (352, "III"), (353, "IV"))),
    "stage IV counts as metastatic": lambda p: "IV" not in ever(p, 147) or "转移" in ever(p, 156),
    "metastasis sites only when metastatic": lambda p: not ever(p, 107) or "转移" in ever(p, 156),
    "drug details only for patients on drugs": lambda p: not ever(p, 2) or "是" in ever(p, 160),
    "surgery name only after surgery": lambda p: not ever(p, 182) or "是" in ever(p, 162),
    "adverse event names only when an event is recorded": lambda p: not ever(p, 215) or "是" in ever(p, 168),
    "diabetes diagnosis matches the pre-diagnosis diabetes point": lambda p: not ({"2型糖尿病", "糖尿病"} & ever(p, 141)) or "有" in ever(p, 567),
    "no fact dated after the portrait date": lambda p: all(f["observed_at"] <= "2026-11-16" for f in p["facts"]),
    "no fact dated before the diagnosis": lambda p: all(f["observed_at"] >= p["timeline"]["dx"] for f in p["facts"] if not f["point"].startswith("x_")),
    "scale answers dated after the surgery": lambda p: all(f["observed_at"] >= p["timeline"]["surgery"] for f in p["facts"]
                                                           if f["point"][6:].isdigit() and 627 <= int(f["point"][6:]) <= 741),
}
for name, rule in rules.items():
    fails = [p["id"] for p in patients if not rule(p)]
    print(f"{'ok ' if not fails else 'FAIL'} {name}: {len(patients) - len(fails)}/{len(patients)}" + (f"  e.g. {fails[:5]}" if fails else ""))

# agreement between the generic name and the ingredient (the portrait's own counts differ, so 100% is impossible)
pairs = {"瑞维鲁胺片": "瑞维鲁胺", "注射用双羟萘酸曲普瑞林": "双羟萘酸曲普瑞林", "醋酸戈舍瑞林缓释植入剂": "戈舍瑞林", "地舒单抗注射液": "地舒单抗",
         "比卡鲁胺片": "比卡鲁胺", "注射用醋酸地加瑞克": "地加瑞克", "阿帕他胺片": "阿帕他胺", "达罗他胺片": "达罗他胺"}
tot = hit = 0
for p in patients:
    for gname, ing in pairs.items():
        if gname in ever(p, 2):
            tot += 1
            hit += ing in ever(p, 3)
print(f"generic name carries its ingredient: {hit}/{tot}")
multi = sum(1 for d in portrait["distributions"] if not d["multiple"] and sum(i["count"] for i in d["items"]) > d["fieldCount"])
rep = sum(1 for f, per in values.items() if not f.startswith("x_") for vs in per.values() if len({v for _, v in vs}) > 1 and len({d for d, _ in vs}) > 1)
print(f"single-choice points with repeated assessments in the portrait: {multi}; patient-point pairs with two dated values in the cohort: {rep}")
print("facts:", sum(len(p["facts"]) for p in patients), "| patients:", len(patients))
