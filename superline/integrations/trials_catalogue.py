"""Trial catalogue and the two prescreen tiers (docs/contracts/07-integrations.md, C3).

* `load()` reads and validates `data/trials.json` (built by `scripts/c3_build_trials.py`).
* `prescreen_patient(patient)` checks one patient (his ledger facts) against every trial: eligible /
  uncertain / ineligible, with what is unknown and which extra test would settle it.
* `prescreen_population(trial_id)` runs the structured criteria through `superline.population.prescreen`
  (the vectorised kernel, S2) and publishes one `trial.prescreen` event.

Nothing here makes a model call or a network call.
"""
from __future__ import annotations

import json
import re
from datetime import date
from functools import lru_cache
from pathlib import Path

from .. import bus, clock, ids

TRIALS_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "trials.json"
KERNEL_FIELDS = {"condition", "stage_in", "metastatic", "prior_prostatectomy", "on_adt", "regimen_any", "age_min", "age_max",
                 "ecog_max", "months_since_surgery_min", "months_since_surgery_max", "exclude_diabetes"}
DIAGNOSIS_AND_AGE_FIELDS = {"condition", "age_min", "age_max"}
OPS = {"eq", "ge", "le", "between", "contains"}
ADT_DRUGS = ("曲普瑞林", "戈舍瑞林", "亮丙瑞林", "地加瑞克", "瑞维鲁胺", "比卡鲁胺", "阿帕他胺", "达罗他胺", "恩扎卢胺", "阿比特龙")
NOTICE = "最终能否参加由研究医生判断"
DAYS_PER_MONTH = 30.4375

# What would settle a patient attribute that the ledger does not hold.
ATTR_NEEDS = {
    "age": "出生日期或年龄", "ecog": "门诊医生评估的 ECOG 体力状态评分", "metastatic": "影像分期报告（有无转移）",
    "prior_prostatectomy": "手术记录", "months_since_surgery": "手术日期", "on_adt": "当前用药清单", "adt_months": "内分泌治疗起始日期",
    "psa_latest": "最近一次 PSA 化验", "incontinence": "排尿日记或尿垫使用记录", "neoadjuvant_adt": "用药起始日期与手术日期",
    "urgency_incontinence": "排尿日记（漏尿发生在咳嗽、活动时还是尿急时）", "dx_date": "确诊日期", "regimen": "当前用药清单",
    "has_prostate_cancer": "病理报告", "sex": "性别", "diabetes": "空腹血糖和糖尿病史", "stage": "分期报告",
}


class CatalogueError(ValueError):
    pass


# ---------------------------------------------------------------- catalogue

def validate(doc: dict) -> list[str]:
    """Return a list of problems (empty = valid)."""
    bad: list[str] = []
    seen: set[str] = set()
    trials = doc.get("trials")
    if not isinstance(trials, list) or not trials:
        bad.append("trials: need a non-empty list")
        return bad
    for t in trials:
        tid = t.get("trial_id", "?")
        if tid in seen:
            bad.append(f"{tid}: duplicate")
        seen.add(tid)
        if not (re.match(r"^NCT\d{8}$", tid) or re.match(r"^ChiCTR\d+$", tid) or re.match(r"^SLT-\d{4}$", tid)):
            bad.append(f"{tid}: bad id")
        for k in ("title", "title_zh", "phase", "status", "url", "sites", "criteria", "criteria_source", "checks", "unresolved", "what_happens_zh"):
            if k not in t:
                bad.append(f"{tid}: missing {k}")
        if t.get("criteria_source") not in ("eligibility_text", "title_only"):
            bad.append(f"{tid}: criteria_source")
        crit = t.get("criteria") or {}
        if "condition" in crit and crit["condition"] != "prostate_cancer":
            bad.append(f"{tid}: criteria.condition")
        extra = set(crit) - KERNEL_FIELDS
        if extra:
            bad.append(f"{tid}: unknown kernel fields {sorted(extra)}")
        for c in t.get("checks", []):
            if c.get("op") not in OPS or c.get("kind") not in ("inclusion", "exclusion") or not c.get("source"):
                bad.append(f"{tid}/{c.get('id')}: malformed check")
            if c.get("kernel") and set(c["kernel"]) - KERNEL_FIELDS:
                bad.append(f"{tid}/{c.get('id')}: kernel fields")
        for u in t.get("unresolved", []):
            if not u.get("source") or not u.get("needs_zh"):
                bad.append(f"{tid}/{u.get('id')}: malformed unresolved item")
        if t.get("criteria_source") == "title_only" and not any(u.get("source_kind") == "title" for u in t.get("unresolved", [])):
            bad.append(f"{tid}: title_only trials need the 'full criteria unavailable' item")
        if tid.startswith("SLT-") and not t.get("synthetic"):
            bad.append(f"{tid}: SLT- trials must be marked synthetic")
    return bad


@lru_cache(maxsize=1)
def load(path: str | None = None) -> dict:
    doc = json.loads(Path(path or TRIALS_PATH).read_text(encoding="utf-8"))
    problems = validate(doc)
    if problems:
        raise CatalogueError("; ".join(problems[:6]))
    return doc


def all_trials() -> list[dict]:
    return load()["trials"]


def get_legacy(trial_id: str) -> dict | None:
    try:
        return next((trial for trial in all_trials() if trial["trial_id"] == trial_id), None)
    except FileNotFoundError:
        return None


def get(trial_id: str, *, catalogue=None) -> dict | None:
    """Registry lookup for consent and matching, with legacy structured checks for old callers."""
    from . import trials_v2

    store = trials_v2.catalogue() if catalogue is None else catalogue
    row = store.get(trial_id)
    if row is None:
        try:
            trial_id = trials_v2.records.trial_id(trial_id)
        except ValueError:
            pass
        return get_legacy(trial_id)
    tid = row["trial_id"]
    old = get_legacy(tid)
    display = row["title_zh"]
    if not display and row["title_en"]:
        from .trials_v2.screening import translated_title
        display = translated_title(row, store)
    display = display or trials_v2.title(row)
    defaults = {
        "checks": [], "unresolved": [{"kind": "inclusion", "text_zh": "需逐条核对登记标准",
                                     "source": "Registration criteria require verification",
                                     "needs_zh": "由研究团队核对完整的入选和排除标准"}],
        "criteria": {}, "criteria_source": "title_only",
    }
    return {**(old or defaults), "trial_id": tid, "title": row["title_en"] or display,
            "title_zh": display, "registry": row["registry"], "url": row["url"], "phase": row["phase"],
            **{key: row[key] for key in ("what_happens", "duration_min_est") if key in row}}


def brief(t: dict) -> dict:
    return {k: t[k] for k in ("trial_id", "title", "title_zh", "phase", "status", "status_zh", "url", "sites", "access", "criteria_source")}


def star_list() -> list[dict]:
    """Single bright stars for the star-map layout (06-population.md)."""
    return [{"trial_id": t["trial_id"], "title": t["title_zh"]} for t in all_trials()]


# ---------------------------------------------------------------- patient attributes from the ledger

def _facts(patient: str) -> list[dict]:
    from .. import ledger
    return list(ledger.facts(patient, until=clock.real.iso()) or [])


def _by_point(facts: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for f in facts:
        out.setdefault(f["point"], []).append(f)
    for v in out.values():
        v.sort(key=lambda f: str(f.get("observed_at", "")))
    return out


def _vals(rows: list[dict] | None) -> list:
    out = []
    for r in rows or []:
        v = r["value"]
        out.extend(v if isinstance(v, list) else [v])
    return out


def _latest(rows: list[dict] | None):
    if not rows:
        return None
    v = rows[-1]["value"]
    return v[-1] if isinstance(v, list) and v else v


def _day(s) -> date | None:
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def _num(v) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    m = re.match(r"^\s*(\d+(?:\.\d+)?)", str(v)) if v is not None else None
    return float(m.group(1)) if m else None


def patient_attributes(patient: str, today: date | None = None) -> dict:
    """Facts the criteria refer to, from the ledger. An unknown value is None (never guessed)."""
    today = today or clock.real.today()
    fb = _by_point(_facts(patient))
    a: dict = {}
    dx = fb.get("point_147") or fb.get("point_171") or fb.get("point_153")
    a["has_prostate_cancer"] = True if (fb.get("point_171") or fb.get("point_147") or any("前列腺癌" in str(v) for v in _vals(fb.get("point_141")))) else None
    a["sex"] = "男" if a["has_prostate_cancer"] else None
    a["age"] = _num(_latest(fb.get("x_age")))
    a["dx_date"] = (dx[0]["observed_at"][:10] if dx else None)
    a["stage"] = _latest(fb.get("point_147"))
    ecog = _num(_latest(fb.get("point_158")))
    a["ecog"] = int(ecog) if ecog is not None else None
    mets = _latest(fb.get("point_156"))
    a["metastatic"] = True if mets == "转移" else (False if mets == "无" else None)

    surg_rows = [r for r in (fb.get("point_162") or []) if r["value"] == "是"] + list(fb.get("point_182") or [])
    surg = min((_day(r["observed_at"]) for r in surg_rows if _day(r["observed_at"])), default=None)
    if surg:
        a["prior_prostatectomy"] = True
        a["surgery_date"] = surg.isoformat()
        a["months_since_surgery"] = round((today - surg).days / DAYS_PER_MONTH, 2)
    else:
        a["prior_prostatectomy"] = False if _latest(fb.get("point_162")) == "否" else None
        a["surgery_date"] = None
        a["months_since_surgery"] = None

    names_pt = "point_3" if fb.get("point_3") else "point_2"          # generic short names, else full product names
    a["regimen_rows"] = [(str(v), r["observed_at"][:10]) for r in fb.get(names_pt, []) for v in (r["value"] if isinstance(r["value"], list) else [r["value"]])]
    a["regimen"] = sorted({d for d, _ in a["regimen_rows"]})
    a["regimen_frequency"] = sorted({str(v) for v in _vals(fb.get("point_56"))})
    adt_rows = [r for p in (names_pt,) for r in (fb.get(p) or [])
                if any(k in str(r["value"] if not isinstance(r["value"], list) else " ".join(map(str, r["value"]))) for k in ADT_DRUGS)]
    if adt_rows:
        start = min(_day(r["observed_at"]) for r in adt_rows)
        a["on_adt"] = True
        a["adt_months"] = round((today - start).days / DAYS_PER_MONTH, 2)
        a["adt_start"] = start.isoformat()
        a["neoadjuvant_adt"] = (start < surg) if surg else None
    else:
        a["on_adt"] = False if fb.get("point_160") or fb.get("point_2") or fb.get("point_3") else None
        a["adt_months"] = 0.0 if a["on_adt"] is False else None
        a["adt_start"] = None
        a["neoadjuvant_adt"] = False if a["on_adt"] is False else None

    psa = [(r["observed_at"][:10], _num(r["value"])) for r in fb.get("x_tpsa", []) if _num(r["value"]) is not None]
    a["psa_series"] = psa
    a["psa_latest"] = psa[-1][1] if psa else None
    a["testosterone"] = _num(_latest(fb.get("x_testosterone")))

    dm = _latest(fb.get("point_567"))
    dm_dx = any("糖尿病" in str(v) for v in _vals(fb.get("point_141")))
    a["diabetes"] = True if (dm == "有" or dm_dx) else (False if dm == "无" else None)
    a["comorbidities"] = [str(v) for v in _vals(fb.get("point_141")) if v != "前列腺癌"]

    pads = _num(_latest(fb.get("x_pads")))
    pads_scale = _num(_latest(fb.get("point_643")))
    leak_ae = any("漏尿" in str(v) for v in _vals(fb.get("point_215")))
    leak_g = _num(_latest(fb.get("x_leak_g"))) or _num(_latest(fb.get("point_637")))
    a["pads_per_day"] = pads if pads is not None else pads_scale
    a["leak_g"] = leak_g
    if (a["pads_per_day"] or 0) > 0 or leak_ae or (leak_g or 0) >= 2:
        a["incontinence"] = True
    elif a["pads_per_day"] == 0:
        a["incontinence"] = False
    else:
        a["incontinence"] = None
    triggers = [str(v) for v in _vals(fb.get("point_632"))]
    if triggers:
        a["urgency_incontinence"] = any(("尿急" in t or "来不及" in t or "急" in t) for t in triggers)
    else:
        a["urgency_incontinence"] = None
    a["smoker"] = _latest(fb.get("point_22"))
    a["gleason"] = (str(_latest(fb.get("point_484")))[:1] + "+" + str(_latest(fb.get("point_485")))[:1]) if fb.get("point_484") and fb.get("point_485") else None
    a["surgery_name"] = _latest(fb.get("point_182"))
    a["_facts"] = {k: len(v) for k, v in fb.items()}
    return a


# ---------------------------------------------------------------- one trial, one patient

def _format_actual(attr: str, value) -> str:
    if isinstance(value, (list, tuple)):
        return "、".join(_format_actual(attr, item) for item in value if item is not None) or "未记录"
    if isinstance(value, bool):
        return "有" if value else "没有"
    if attr in ("months_since_surgery", "adt_months"):
        return f"约 {value:.1f} 个月"
    if attr == "psa_latest":
        return f"最近 PSA {value:g} ng/mL"
    units = {"age": "岁", "ecog": "分", "pads_per_day": "片/天", "leak_g": "g", "testosterone": "nmol/L"}
    if attr in units:
        return f"{value:g} {units[attr]}"
    return str(value)


def _eval_op(op: str, actual, value) -> bool:
    if op == "eq":
        return actual == value
    if op == "ge":
        return actual >= value
    if op == "le":
        return actual <= value
    if op == "between":
        return value[0] <= actual <= value[1]
    if op == "contains":
        return any(value in str(x) for x in actual)
    raise CatalogueError(op)


def evaluate_check(c: dict, attrs: dict) -> dict:
    """result: met | not_met | unknown for the statement as written; effect: pass | blocks | unknown."""
    attr, actual = c["attr"], attrs.get(c["attr"])
    # A surgery-relative window or limit means "applies if he had surgery": no surgery decides it directly.
    if attr == "months_since_surgery" and actual is None and attrs.get("prior_prostatectomy") is False:
        res, evidence = "not_met", "您没有做过前列腺手术"
    elif actual is None:
        res, evidence = "unknown", ""
    else:
        res = "met" if _eval_op(c["op"], actual, c["value"]) else "not_met"
        evidence = f"您的情况：{_format_actual(attr, actual)}"
    if res == "unknown":
        effect = "unknown"
    elif c["kind"] == "inclusion":
        effect = "pass" if res == "met" else "blocks"
    else:
        effect = "blocks" if res == "met" else "pass"
    return {"id": c["id"], "kind": c["kind"], "text_zh": c["text_zh"], "result": res, "effect": effect, "evidence_zh": evidence,
            "needs_zh": c.get("needs_zh") or ATTR_NEEDS.get(attr) if res == "unknown" else None, "source": c["source"]}


def prescreen_one(trial: dict, attrs: dict) -> dict:
    rows = [evaluate_check(c, attrs) for c in trial["checks"]]
    blocks = [r for r in rows if r["effect"] == "blocks"]
    unknown = [r for r in rows if r["effect"] == "unknown"]
    unresolved = [{"id": u.get("id", "registry-criteria"), "kind": u["kind"], "text_zh": u["text_zh"],
                   "result": "unknown", "effect": "unknown", "evidence_zh": "",
                   "needs_zh": u["needs_zh"], "source": u["source"]} for u in trial["unresolved"]]
    if blocks:
        status = "ineligible"
    elif unknown or unresolved:
        status = "uncertain"
    else:
        status = "eligible"
    needs = []
    for r in unknown + unresolved:
        if r["needs_zh"] and r["needs_zh"] not in needs:
            needs.append(r["needs_zh"])
    return {"trial_id": trial["trial_id"], "status": status, "checks": rows + unresolved,
            "passed": [r for r in rows if r["effect"] == "pass"], "blocking": blocks, "unknown": unknown + unresolved,
            "needs": needs, "criteria_source": trial["criteria_source"]}


def prescreen_patient(patient: str = ids.ZHOU, today: date | None = None) -> dict:
    """Every trial against one patient. `trials` is sorted: eligible, then uncertain, then ineligible; inside a
    group trials with a site in China first, then by relevance."""
    attrs = patient_attributes(patient, today)
    order = {"eligible": 0, "uncertain": 1, "ineligible": 2}
    out = []
    for t in all_trials():
        r = prescreen_one(t, attrs)
        r["trial"] = brief(t)
        r["relevance"] = t["relevance"]
        out.append(r)
    out.sort(key=lambda r: (order[r["status"]], r["trial"]["access"] != "china", -r["relevance"], r["trial_id"]))
    counts = {k: sum(1 for r in out if r["status"] == k) for k in order}
    return {"patient": patient, "attributes": attrs, "trials": out, "counts": counts}


# ---------------------------------------------------------------- population tier

def prescreen_population(trial_id: str, publish: bool = True) -> dict:
    """Run the trial's structured criteria through the population kernel; publish `trial.prescreen`."""
    from .. import population
    t = get_legacy(trial_id)
    if t is None:
        raise KeyError(trial_id)
    criteria = t["criteria"] or {}
    if t["criteria_source"] == "title_only":
        res = population.prescreen({})
        res["unknown_fields"] = {"criteria": res["uncertain"]} if res["uncertain"] else {}
    else:
        res = population.prescreen(criteria)
        # Diagnosis and age alone cannot resolve a trial with outstanding entry criteria.
        if criteria.keys() <= DIAGNOSIS_AND_AGE_FIELDS and t["unresolved"] and res["eligible"]:
            res["uncertain"] += res["eligible"]
            res["unknown_fields"]["eligibility"] = res["uncertain"]
            res["eligible"] = 0
            res["patients_sample"] = []
    res["trial_id"] = trial_id
    res["criteria"] = t["criteria"]
    res["criteria_source"] = t["criteria_source"]
    if publish:
        bus.publish({
            "kind": "trial.prescreen", "source": "system", "actor": {"type": "trial", "id": trial_id},
            "data": {"trial_id": trial_id, "eligible": int(res["eligible"])},
            "text": f"试验 {trial_id} 初筛完成：{int(res['eligible'])} 位患者符合，{int(res.get('uncertain', 0))} 位待确认",
        })
    return res


def match_duration(trial, store=None):
    from .matching import JobStore

    return trial.get("duration_min_est") or (store if store is not None else JobStore()).duration_estimate()


def consent_summary(trial_id: str, store=None, *, trial=None) -> dict:
    """Data for the consent card (`GET /app/v1/consents/{trial_id}`, S1 serves it)."""
    t = get(trial_id) if trial is None else trial
    if t is None:
        raise KeyError(trial_id)
    purpose = t.get("what_happens") or (f"平台逐条对照《{t['title_zh']}》的入选和排除标准，"
                                       "告诉您哪些符合、哪些不符合、哪些还要补检查。")
    if not purpose.endswith(("。", "！", "？")):
        purpose += "。"
    return {"trial_id": t["trial_id"], "title": t["title_zh"],
            "what_happens": ("我会把您的病情摘要（不含姓名，只含诊断、分期、手术时间、用药、PSA、体力状态、合并症和漏尿情况）发给 EviMed 平台。"
                             + purpose + NOTICE + "。"),
            "duration_min_est": match_duration(t, store)}


# ---------------------------------------------------------------- the summary sent to the platform

SUMMARY_MAX = 2000


def _lab_evidence(row):
    label = row.get("source_label")
    return f"{row['observed_at'][:10]}{f'（{label}）' if label else ''}"


def patient_summary(patient: str = ids.ZHOU, today: date | None = None) -> str:
    """Plain-Chinese case summary for the platform: no name, no ids; only what the ledger holds."""
    a = patient_attributes(patient, today)
    parts: list[str] = []
    who = "男性" if a["sex"] else "患者"
    parts.append(f"{who}，{int(a['age'])} 岁。" if a["age"] else f"{who}，年龄未知。")
    dx = "前列腺癌" + ("（腺癌）" if a["has_prostate_cancer"] else "")
    bits = [dx]
    if a["gleason"]:
        bits.append(f"Gleason {a['gleason']}")
    if a["stage"]:
        bits.append(f"TNM {a['stage']} 期")
    parts.append("，".join(bits) + (f"，{a['dx_date'][:7]} 确诊。" if a["dx_date"] else "。"))
    if a["metastatic"] is False:
        parts.append("无复发或转移。")
    elif a["metastatic"] is True:
        parts.append("有转移。")
    if a["prior_prostatectomy"]:
        parts.append(f"{a['surgery_date']} 行{a['surgery_name'] or '前列腺癌根治术'}（根治性），距今约 {a['months_since_surgery']:.1f} 个月。")
    elif a["prior_prostatectomy"] is False:
        parts.append("未做前列腺手术。")
    if a["regimen"]:
        drugs = "、".join(f"{d}（{day} 起）" for d, day in a["regimen_rows"])
        freq = "；给药频率：" + "、".join(a["regimen_frequency"]) if a["regimen_frequency"] else ""
        parts.append(f"术后辅助治疗：{drugs}{freq}。")
    by_point = _by_point(_facts(patient))
    psa = [f"{_lab_evidence(row)} {value:g}" for row in by_point.get("x_tpsa", [])
           if (value := _num(row["value"])) is not None]
    if psa:
        parts.append("PSA（ng/mL）：" + "；".join(psa) + "。")
    if a["testosterone"] is not None:
        evidence = _lab_evidence(by_point["x_testosterone"][-1])
        parts.append(f"{evidence} 睾酮 {a['testosterone']:g} nmol/L。")
    parts.append(f"ECOG 体力状态 {a['ecog']}。" if a["ecog"] is not None else "ECOG 体力状态未评估。")
    com = list(a["comorbidities"])
    if a["diabetes"] is False:
        com.append("无糖尿病")
    parts.append("合并症：" + ("、".join(com) if com else "无已知") + "。")
    cont = []
    if a["pads_per_day"] is not None:
        cont.append(f"每天用尿垫约 {a['pads_per_day']:g} 片")
    if a["leak_g"] is not None:
        observations = by_point.get("x_leak_g") or by_point["point_637"]
        cont.append(f"{_lab_evidence(observations[-1])} 1 小时尿垫试验漏尿 {a['leak_g']:g} g")
    if a["urgency_incontinence"] is False:
        cont.append("漏尿多在咳嗽、活动时（压力性）")
    parts.append("术后尿控：" + "，".join(cont) + "，仍在恢复中。" if cont else "术后尿控：无记录。")
    parts.append("以上之外的信息没有记录，按未知处理。")
    text = "".join(parts)
    return text[:SUMMARY_MAX]
