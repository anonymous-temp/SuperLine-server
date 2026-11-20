"""Patient card and list projections for the trial catalogue."""
from datetime import date

from ... import ids
from . import screening
from .records import DISPLAY_FIELDS, EXTRAS, missing_fields, title

FIT = {"possible": "可能符合", "unknown": "还不确定", "ineligible": "初筛有不符合项"}
RECRUIT_RANK = {value: n for n, value in enumerate(
    ("招募中", "邀请入组", "尚未招募", "进行中（招募状态未确认）", "进行中（不再招募）"))}
FIT_RANK = {value: n for n, value in enumerate(FIT)}
STUDY_TYPES = {"INTERVENTIONAL": "干预性研究", "OBSERVATIONAL": "观察性研究",
               "EXPANDED_ACCESS": "扩展用药研究"}
NOT_PROVIDED = "初筛没给出"


def sort_key(card):
    stamp = card.get("last_update")
    full_date = (stamp + "-01-01")[:10] if stamp else None
    newest = date.fromisoformat(full_date).toordinal() if full_date else 0
    return (FIT_RANK[card["fit_status"]], card.get("relevance_tier", "C"),
            RECRUIT_RANK.get(card.get("recruiting"), len(RECRUIT_RANK)), -newest, card["trial_id"])


def _assessment(row, store, patient, facts_hash):
    criteria = screening.criteria_for(row)
    if not store or patient != ids.ZHOU or not criteria:
        return None
    if facts_hash is None:
        facts_hash = screening.digest(screening.facts_for(patient))
    return store.assessment(patient, row["trial_id"], screening.assessment_key(row, criteria, facts_hash))


def _state(row, result):
    eligibility = row["eligibility"]
    description = (result or {}).get("what") or row["title_zh"]
    if not description:
        english = row.get("brief_title_en") or row["title_en"]
        description = f"研究题目为《{english}》" if english else "这项研究的题目待补充"
    description = " ".join(description.split()).rstrip(" 。！？")
    if not result:
        reason = "缺登记库完整入排标准" if not screening.criteria_for(row) else "还需核对病历和入排标准"
        return "unknown", "待判定", f"{description}。初筛待判定，{reason}。", [], [reason]
    assessment = result["assessment"]
    blocks = [a["reason"] for a in assessment if a["effect"] == "blocks"]
    passed = [a["reason"] for a in assessment if a["effect"] == "pass"]
    needs = list(dict.fromkeys(a["needs"] for a in assessment if a["effect"] == "unknown" and a["needs"]))
    incomplete = any(eligibility.get(key) is None for key in ("inclusion", "exclusion"))
    if incomplete:
        needs.append("缺登记库完整入排标准")
    status = "ineligible" if blocks else ("unknown" if needs else "possible")
    fit = {"ineligible": "初筛有不符合项", "unknown": "能否参加还需确认", "possible": "按已登记标准初筛可能符合"}[status]
    missing = f"还需确认{needs[0].rstrip('。')}" if needs else "入组资格由研究医生确认"
    return status, "已初筛", f"{description}。{fit}，{missing}。", blocks or passed, needs


def make_card(row, *, store=None, patient=ids.ZHOU, facts_hash=None, match=None):
    result = _assessment(row, store, patient, facts_hash)
    card = {key: row[key] for key in DISPLAY_FIELDS}
    card.update({key: row[key] for key in EXTRAS if key in row})
    if store and card["title_en"] and not card["title_zh"]:
        card["title_zh"] = store.translated(row["trial_id"], screening.title_key(row))
    fit, state, plain, why, needs = _state(card, result)
    return {**card, "assessment": result["assessment"] if result else None, "assessment_status": state,
            "plain": plain, "fit_status": fit, "missing_fields": missing_fields(card), "match": match,
            "relevance_tier": row["relevance_tier"], "topic_tags": row["topic_tags"], "sources": row["sources"],
            "title": title(card), "fit": FIT[fit], "why": why[:3], "unknown": needs[:3]}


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
