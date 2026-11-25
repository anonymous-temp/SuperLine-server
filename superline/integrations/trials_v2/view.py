"""Patient card and list projections for the trial catalogue."""
from datetime import date
import re

from ... import ids
from ..matching import review_display_value
from . import screening, visual as visual_mod
from .sources import recruiting_label
from .records import DISPLAY_FIELDS, EXTRAS, missing_fields, strings, title

FIT = {"possible": "可能符合", "unknown": "还说不准", "ineligible": "不符合"}
RECRUIT_RANK = {value: n for n, value in enumerate(
    ("正在招人", "只接受邀请", "还没开始招人", "在进行，没写还招不招人", "在进行，不再招人"))}
FIT_RANK = {value: n for n, value in enumerate(FIT)}
STUDY_TYPES = {"INTERVENTIONAL": "干预性研究", "OBSERVATIONAL": "观察性研究",
               "EXPANDED_ACCESS": "扩展用药研究"}
NOT_PROVIDED = "登记里没写"
PROSTATE_DISEASE = re.compile(
    r"\bprostat(?:e|ic) (?:cancers?|carcinomas?|adenocarcinomas?|neoplasms?|and bladder cancers?)\b|"
    r"\b(?:m?CRPC|m?HSPC|m?CSPC)\b|\bPSA progression\b|前列腺(?:癌|腺癌|肿瘤)", re.I,
)
PROSTATE_SURGERY = re.compile(r"\b(?:post-?)?prostatectomy\b|前列腺根治术|(?<!膀胱)前列腺切除", re.I)
CANCER_CONDITION = re.compile(r"\b(?:cancers?|carcinomas?|neoplasms?|tumou?rs?|sarcomas?)\b|癌|瘤", re.I)
NEEDS_PREFIX = re.compile(r"^(?:(?:还|仍)?需(?:要)?(?:补充|确认|核对|提供)[\s：:，,]*)+")


def concerns_prostate_cancer(row):
    # Registry conditions and titles identify study populations. Keywords and criteria can mention a different disease.
    raw = row.get("conditions")
    conditions = [raw] if isinstance(raw, str) else strings(raw)
    titles = [row.get(key) or "" for key in ("title_zh", "title_en", "brief_title_en")]
    if any(PROSTATE_DISEASE.search(field) for field in conditions + titles):
        return True
    return (not any(CANCER_CONDITION.search(condition) for condition in conditions)
            and any(PROSTATE_SURGERY.search(field) for field in conditions + titles))


def recruiting_now(value):
    return value in {"正在招人", "招募中", "RECRUITING"}


def patient_fit(fit, recruiting):
    return "unknown" if fit == "possible" and not recruiting_now(recruiting) else fit


def sort_key(card):
    stamp = card.get("last_update")
    full_date = (stamp + "-01-01")[:10] if stamp else None
    newest = date.fromisoformat(full_date).toordinal() if full_date else 0
    return (FIT_RANK[card["fit_status"]], card.get("relevance_tier", "C"),
            RECRUIT_RANK.get(recruiting_label(card.get("recruiting")), len(RECRUIT_RANK)), -newest, card["trial_id"])


def _assessment(row, store, patient, facts_hash):
    criteria = screening.criteria_for(row)
    if not store or patient != ids.ZHOU or not criteria:
        return None
    if facts_hash is None:
        facts_hash = screening.digest(screening.facts_for(patient))
    return store.assessment(patient, row["trial_id"], screening.assessment_key(row, criteria, facts_hash))


def _description(row, result):
    description = (result or {}).get("what") or row["title_zh"]
    if not description:
        english = row.get("brief_title_en") or row["title_en"]
        description = f"研究题目为《{english}》" if english else "这项研究没写题目"
    return " ".join(description.split()).rstrip(" 。！？")


def _state(row, result):
    eligibility = row["eligibility"]
    description = _description(row, result)
    if not result:
        reason = "登记里没有完整的参加条件" if not screening.criteria_for(row) else "还要对照病历和参加条件看"
        return "unknown", "待判定", f"{description}。还没粗看，{reason}。", [], [reason]
    assessment = result["assessment"]
    blocks = [a["reason"] for a in assessment if a["effect"] == "blocks"]
    passed = [a["reason"] for a in assessment if a["effect"] == "pass"]
    needs = list(dict.fromkeys(a["needs"] for a in assessment if a["effect"] == "unknown" and a["needs"]))
    incomplete = any(eligibility.get(key) is None for key in ("inclusion", "exclusion"))
    if incomplete:
        needs.append("登记里没有完整的参加条件")
    status = "ineligible" if blocks else ("unknown" if needs else "possible")
    fit = {"ineligible": "不符合", "unknown": "能不能参加还说不准", "possible": "按登记的条件粗看，可能符合"}[status]
    if needs:
        detail = needs[0].strip().rstrip(" 。！？")
        detail = NEEDS_PREFIX.sub("", detail) or detail
        missing = detail if detail.startswith("缺") else f"还缺{detail}"
        plain = f"{description}。{fit}。{missing}。"
    else:
        plain = f"{description}。{fit}。"
    return status, "已初筛", plain, passed, needs


def make_card(row, *, store=None, patient=ids.ZHOU, facts_hash=None, match=None):
    result = review_display_value(_assessment(row, store, patient, facts_hash))
    card = {key: row[key] for key in DISPLAY_FIELDS}
    card.update({key: row[key] for key in EXTRAS if key in row})
    fields = {}
    if store:
        if patient == ids.ZHOU and row["relevance_tier"] in ("A", "B"):
            fields = store.translated_fields(row["trial_id"], screening.translation_key(row)) or {}
        card["title_zh"] = screening.translated_title(row, store, fields)
    if "arms_zh" in fields:
        card["arms_zh"] = [{**localized, "role": original["role"]}
                           for localized, original in zip(fields["arms_zh"], card["arms"], strict=True)]
    if "primary_endpoints_zh" in fields:
        card["primary_endpoints_zh"] = fields["primary_endpoints_zh"]
    fit, state, plain, why, needs = _state(card, result)
    card["recruiting"] = recruiting_label(card.get("recruiting"))
    fit_label = FIT[fit]
    if match and match["status"] == "done" and not match.get("historical"):
        fit = {"eligible": "possible", "ineligible": "ineligible"}.get(match["verdict"], "unknown")
        fit_label = "不符合" if fit == "ineligible" else FIT[fit]
        detail = match.get("count_text")
        plain = f"{_description(card, result)}。一条条对过：{match['verdict_zh']}。"
        if detail:
            plain += f"{detail}。"
        why = [c["reason"] or c["text"] for c in match["criteria"] if c["effect"] == "pass"]
        needs = match["open_questions"]
    if not recruiting_now(card.get("recruiting")):
        fit = patient_fit(fit, card.get("recruiting"))
        fit_label = FIT[fit]
        plain = f"{_description(card, result)}。{card['recruiting'] or '还不知道招不招人'}。"
    return finish_card({**card, "assessment": result["assessment"] if result else None, "assessment_status": state,
            "plain": plain, "fit_status": fit, "missing_fields": missing_fields(card), "match": match,
            "relevance_tier": row["relevance_tier"], "topic_tags": row["topic_tags"], "sources": row["sources"],
            "title": title(card), "fit": fit_label, "why": why[:3], "unknown": needs[:3], "open_questions": needs})


def finish_card(card):
    card["visual"] = visual_mod.visual(card)
    return card


def summary(card):
    result = {key: card[key] for key in ("trial_id", "registry", "url", "title_zh", "title_en", "phase", "recruiting",
                                        "last_update", "plain", "fit_status", "assessment_status", "relevance_tier",
                                        "title", "fit", "why", "unknown")}
    raw_type = (card.get("design") or {}).get("study_type")
    result["study_type"] = STUDY_TYPES.get(raw_type, raw_type) if isinstance(raw_type, str) and raw_type else NOT_PROVIDED
    criteria = screening.criteria_for(card)
    effects = {(item["kind"], item["text"]): item["effect"] for item in card.get("assessment") or []}
    ranked = sorted(criteria, key=lambda item: {"blocks": 0, "unknown": 1, "pass": 2}.get(
        effects.get((item["kind"], item["text"])), 1))
    key_criteria = {}
    for kind in ("inclusion", "exclusion"):
        first = next((item for item in ranked if item["kind"] == kind), None)
        if first:
            key_criteria[kind] = [first["text"]]
            ranked.remove(first)
    for item in ranked[:3 - len(key_criteria)]:
        key_criteria.setdefault(item["kind"], []).append(item["text"])
    result["key_criteria"] = {kind: [text if len(text) <= 140 else text[:139] + "…" for text in group]
                              for kind, group in key_criteria.items()} or NOT_PROVIDED
    return result
