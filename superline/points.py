"""The 154 portrait points (data/seed/point-dictionary.json, units from the portrait sample) plus the
extension points `x_*` (docs/contracts/03-ledger.md), and the continence-level rule (00-names.md)."""
from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path

SEED = Path(__file__).resolve().parent.parent / "data" / "seed"

CLINICAL_LABELS = json.loads((SEED / "lab-labels.json").read_text(encoding="utf-8"))

LEGACY_TRIAL_CODES = json.loads((SEED / "legacy-trial-codes.json").read_text(encoding="utf-8"))


@dataclass(frozen=True)
class Point:
    key: str
    name: str
    kind: str                      # choice | number | text
    options: tuple[str, ...] = ()
    multiple: bool = False
    unit: str = ""
    group: str = ""
    lo: float | None = None
    hi: float | None = None

    def check(self, value) -> str | None:
        """None when the value fits, else an error code."""
        if self.kind == "choice":
            vals = value if (self.multiple and isinstance(value, list)) else [value]
            return None if all(isinstance(v, str) and v in self.options for v in vals) else "invalid_value"
        if self.kind == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return "invalid_value"
            if (self.lo is not None and value < self.lo) or (self.hi is not None and value > self.hi):
                return "invalid_value"
            return None
        if self.kind == "care_team":
            return None if valid_care_team(value) else "invalid_value"
        return None if isinstance(value, str) and len(value) <= 200 else "invalid_value"


def valid_care_team(value):
    return isinstance(value, list) and bool(value) and all(
        isinstance(entry, dict) and not (entry.keys() - {"department", "doctor"})
        and isinstance(entry.get("department"), str) and bool(entry["department"].strip())
        and ("doctor" not in entry or isinstance(entry["doctor"], str) and bool(entry["doctor"].strip()))
        for entry in value
    )


EXTENSION = [
    Point("x_pads", "当天用垫片数", "number", unit="片", group="continence", lo=0, hi=10),
    Point("x_nocturia", "夜间起夜次数", "number", unit="次", group="continence", lo=0, hi=8),
    Point("x_pfmt_sets", "当天盆底肌训练组数", "number", unit="组", group="continence", lo=0, hi=6),
    Point("x_leak_g", "1小时尿垫试验漏尿量", "number", unit="g", group="continence", lo=0, hi=200),
    Point("x_tpsa", "总PSA", "number", unit="ng/mL", group="labs", lo=0, hi=10000),
    Point("x_fpsa", "游离PSA", "number", unit="ng/mL", group="labs", lo=0, hi=10000),
    Point("x_testosterone", "睾酮", "number", unit="nmol/L", group="labs", lo=0, hi=60),
    Point("x_glucose", "空腹血糖（随访）", "number", unit="mmol/L", group="labs", lo=1, hi=40),
    Point("x_hba1c", "糖化血红蛋白", "number", unit="%", group="labs", lo=2, hi=20),
    Point("x_cea", "癌胚抗原", "number", unit="ng/mL", group="labs", lo=0, hi=100000),
    Point("x_cyfra211", "细胞角蛋白19片段", "number", unit="ng/mL", group="labs", lo=0, hi=10000),
    Point("x_nse", "神经元特异性烯醇化酶", "number", unit="ng/mL", group="labs", lo=0, hi=10000),
    Point("x_wbc", "白细胞计数", "number", unit="×10⁹/L", group="labs", lo=0, hi=500),
    Point("x_neut", "中性粒细胞计数", "number", unit="×10⁹/L", group="labs", lo=0, hi=500),
    Point("x_hgb", "血红蛋白", "number", unit="g/L", group="labs", lo=0, hi=300),
    Point("x_plt", "血小板计数", "number", unit="×10⁹/L", group="labs", lo=0, hi=3000),
    Point("x_injection", "注射记录", "text", group="drugs"),
    Point("x_care_team", "随访团队", "care_team", group="visits"),
    Point("x_booking", "预约", "text", group="visits"),
    Point("x_symptom", "症状", "text", group="continence"),
    Point("x_note", "备注", "text", group="all"),
    Point("x_age", "年龄", "number", unit="岁", group="all", lo=0, hi=120),
]


def _load() -> dict[str, Point]:
    d = json.load(open(SEED / "point-dictionary.json", encoding="utf-8"))
    units = {}
    try:
        p = json.load(open(SEED / "portrait.sample.json", encoding="utf-8"))
        units = {s["field"]: s.get("unit") or "" for s in p["numericStats"]}
    except FileNotFoundError:
        pass
    out: dict[str, Point] = {}
    for q in d["points"]:
        out[q["field"]] = Point(q["field"], q["name"], q["kind"], tuple(q.get("options") or ()),
                                bool(q.get("multiple")), units.get(q["field"], q.get("unit") or ""), q.get("group") or "")
    for x in EXTENSION:
        out[x.key] = x
    for key, measurement in CLINICAL_LABELS["measurements"].items():
        if key in out:
            out[key] = replace(out[key], unit=measurement["unit"])
        else:
            group = "labs" if measurement["kind"] == "lab" else "vitals"
            out[key] = Point(key, CLINICAL_LABELS["aliases"][key][0], "number",
                             unit=measurement["unit"], group=group)
    return out


ALL: dict[str, Point] = _load()
PORTRAIT_KEYS = [k for k in ALL if k.startswith("point_")]

LEVELS = [("dry", "干爽"), ("nearly", "基本干爽"), ("mild", "轻度漏尿"), ("moderate", "中度漏尿"), ("severe", "重度漏尿")]


def _level_from_pads(p: float) -> int:
    if p <= 0:
        return 0
    if p <= 1:
        return 1
    if p <= 2:
        return 2
    if p <= 4:
        return 3
    return 4


def _level_from_leak(g: float) -> int:
    if g < 2:
        return 0
    if g <= 10:
        return 1
    if g <= 20:
        return 2
    if g <= 50:
        return 3
    return 4


def continence_level(pads: float | None, leak_g: float | None) -> int | None:
    """00-names.md: the worse of the pad-count level and the pad-test level; None if neither known.
    Note: 0 pads with no pad test is level 0 (dry)."""
    levels = []
    if pads is not None:
        levels.append(_level_from_pads(pads))
    if leak_g is not None:
        levels.append(_level_from_leak(leak_g))
    return max(levels) if levels else None
