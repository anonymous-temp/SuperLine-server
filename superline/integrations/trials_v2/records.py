"""Normalization and merge rules for registry data, independent of patient screening."""
from datetime import date
import hashlib
import json
import re
from urllib.parse import urlsplit

REGISTRIES = {"nct": "clinicaltrials.gov", "chictr": "chictr", "slt": "superline"}
TRIAL_ID = re.compile(r"(NCT)([0-9]{8})|(ChiCTR)([0-9]{10})|(SLT)(-[0-9]{4})", re.I)
TITLES = ("title_zh", "title_en")
STRINGS = (*TITLES, "phase", "sponsor", "pi", "recruiting")
DATES = ("start_date", "completion_date", "last_update")
OBJECT_ROWS = {"arms": ("name", "role", "intervention"), "sites": ("name", "city"),
               "contacts": ("name", "phone", "email")}
ENDPOINTS = ("primary_endpoints", "secondary_endpoints")
DISPLAY_FIELDS = ("trial_id", "registry", "url", *STRINGS, *DATES, "design", "arms",
                  *ENDPOINTS, "enrollment", "sites", "contacts", "eligibility")
EXTRAS = ("brief_title_en", "eligibility_meta", "eligibility_text_en", "conditions", "keywords",
          "registered", "china_site_count", "recruiting_raw", "what_happens", "duration_min_est")
TAGS = {
    "post_prostatectomy_incontinence": r"incontinen|尿失禁|pelvic floor|盆底",
    "radical_prostatectomy": r"prostatectom|前列腺(癌)?根治|前列腺切除",
    "adjuvant_or_high_risk_localized": r"adjuvant|辅助|high.risk|高危|localized|局限|locally advanced|局部进展",
    "endocrine_adt": (r"androgen deprivation|\bADT\b|endocrine|内分泌|雄激素|GnRH|triptorelin|曲普瑞林|"
                      r"rezvilutamide|瑞维鲁胺|enzalutamide|apalutamide|darolutamide|abiraterone"),
    "biochemical_recurrence": r"biochemical|PSA (recurrence|progression)|生化复发|rising PSA",
    "radiotherapy": r"radiotherap|radiation|放疗|SBRT|brachy",
    "metastatic_or_crpc_only": r"metastatic|mCRPC|mHSPC|CRPC|去势抵抗|转移",
}


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(dump(value).encode()).hexdigest()


def trial_id(value):
    match = TRIAL_ID.fullmatch(value.strip()) if isinstance(value, str) else None
    if match is None:
        raise ValueError("invalid registration number")
    prefix, number = (x for x in match.groups() if x is not None)
    return ("ChiCTR" if prefix.lower() == "chictr" else prefix.upper()) + number


def string(value):
    return value.strip() or None if isinstance(value, str) else None


def strings(value):
    return [s for item in value if (s := string(item)) is not None] if isinstance(value, list) else []


def registry_date(value):
    value = string(value)
    if value:
        full = {4: value + "-01-01", 7: value + "-01", 10: value}.get(len(value))
        if full:
            try:
                if date.fromisoformat(full).isoformat() == full:
                    return value
            except ValueError:
                pass
    return None


def _url(value):
    if value := string(value):
        try:
            parsed = urlsplit(value)
            if parsed.scheme in ("http", "https") and parsed.hostname and not parsed.username and not parsed.password:
                return value
        except ValueError:
            pass
    return None


def relevance(row):
    text = " ".join(dump(row.get(k)) for k in (*TITLES, "brief_title_en", "conditions", "keywords", "arms"))
    tags = [key for key, pattern in TAGS.items() if re.search(pattern, text, re.I)]
    topics = set(tags)
    advanced = "metastatic_or_crpc_only" in topics
    surgery = "radical_prostatectomy" in topics
    adjuvant = "adjuvant_or_high_risk_localized" in topics
    if (surgery or {"post_prostatectomy_incontinence", "biochemical_recurrence"} & topics
            or (adjuvant and "endocrine_adt" in topics and not advanced)):
        return "A", tags
    if topics - {"metastatic_or_crpc_only"} and (not advanced or adjuvant):
        return "B", tags
    return "C", tags


def missing_fields(row):
    missing = [key for key in DISPLAY_FIELDS if row[key] is None]
    if row["design"]:
        missing.extend(f"design.{key}" for key in ("randomized", "multicenter", "masking") if row["design"][key] is None)
    if row["eligibility"]:
        missing.extend(f"eligibility.{key}" for key in ("inclusion", "exclusion") if row["eligibility"][key] is None)
    for key, fields in OBJECT_ROWS.items():
        for index, item in enumerate(row[key] or []):
            missing.extend(f"{key}.{index}.{field}" for field in fields if item[field] is None)
    return sorted(missing)


def _objects(value, fields):
    rows = []
    for item in value if isinstance(value, list) else []:
        if isinstance(item, dict) and any(item.values()):
            rows.append({**item, **{key: string(item.get(key)) for key in fields}})
    return rows or None


HEADING = re.compile(
    r"^\s*[#*>\-\s]*(?P<context>.*?)(?P<kind>(?:(?:main|key)\s+)?(?:inclusion|exclusion)(?:\s+criteria)?|入选标准|纳入标准|排除标准)"
    r"(?:[\s*]*[：:]\s*(?P<text>.*)|[\s*]*)$", re.I,
)
BULLET = re.compile(r"^\s*(?:[\-+*•▪‣]\s+|\d+[.)、]\s*|\(\d+\)\s*|[a-z][.)]\s+)", re.I)
NO_CRITERIA = re.compile(r"(?:none|none known|no (?:specific )?(?:inclusion |exclusion )?criteria|不适用|无)[.。]?", re.I)


def criteria_text(text):
    if not string(text):
        return None
    sections = {"inclusion": None, "exclusion": None}
    kind, parts, context, indent = None, [], "", None
    for line in [*text.splitlines(), "Exclusion Criteria:"]:
        heading = HEADING.fullmatch(line)
        if heading:
            if kind is not None and parts:
                if len(parts) == 1 and NO_CRITERIA.fullmatch(parts[0]):
                    sections[kind] = sections[kind] or []
                else:
                    sections[kind] = (sections[kind] or []) + [f"[{context}] {part}" if context else part for part in parts]
            marker = heading["kind"].lower()
            kind = "exclusion" if "exclusion" in marker or marker == "排除标准" else "inclusion"
            context = heading["context"].strip()
            indent = None
            parts = [heading["text"].strip()] if heading["text"] and heading["text"].strip() else []
            continue
        if not line.strip() or kind is None:
            continue
        if bullet := BULLET.match(line):
            if item := line[bullet.end():].strip():
                level = len(line) - len(line.lstrip())
                if parts and indent is not None and level > indent:
                    parts[-1] += " " + line.strip()
                else:
                    parts.append(item)
                    indent = level
        elif parts:
            parts[-1] += " " + line.strip()
        else:
            parts.append(line.strip())
    return sections if any(item is not None for item in sections.values()) else None


def normalize(raw):
    tid = trial_id(raw.get("trial_id"))
    prefix = tid.rstrip("0123456789-").lower()
    row = {"trial_id": tid, "registry": REGISTRIES[prefix], "url": _url(raw.get("url"))}
    row.update({key: string(raw.get(key)) for key in STRINGS})
    row.update({key: registry_date(raw.get(key)) for key in DATES})
    for key, fields in OBJECT_ROWS.items():
        row[key] = _objects(raw.get(key), fields)
    for arm in row["arms"] or []:
        if arm["role"] not in ("experimental", "control"):
            if arm["role"]:
                arm.setdefault("registry_role", arm["role"])
            arm["role"] = None
    for key in ENDPOINTS:
        row[key] = strings(raw.get(key)) or None

    design = raw.get("design")
    design = design if isinstance(design, dict) else {}
    normalized = {**design, **{key: design.get(key) if type(design.get(key)) is bool else None
                              for key in ("randomized", "multicenter")}, "masking": string(design.get("masking"))}
    row["design"] = normalized if any(v is not None for v in normalized.values()) else None

    count = raw.get("enrollment")
    if isinstance(count, str) and re.fullmatch(r"[0-9]{1,9}", count.strip()):
        count = int(count)
    row["enrollment"] = count if type(count) is int and count >= 0 else None

    original = raw.get("eligibility_text_en")
    criteria = raw.get("eligibility")
    if not isinstance(criteria, dict) and string(original):
        criteria = criteria_text(original)
    row["eligibility"] = None
    if isinstance(criteria, dict):
        sections = {key: strings(criteria[key]) if isinstance(criteria.get(key), list) else None
                    for key in ("inclusion", "exclusion")}
        if any(v is not None for v in sections.values()):
            row["eligibility"] = sections

    for key in EXTRAS:
        if key in raw:
            row[key] = raw[key]
    if "what_happens" in row:
        row["what_happens"] = string(row["what_happens"])
    if "duration_min_est" in row:
        minutes = row["duration_min_est"]
        row["duration_min_est"] = minutes if type(minutes) is int and minutes > 0 else None
    row["registered"] = registry_date(row.get("registered"))
    row["sources"] = sorted(set(strings(raw.get("sources"))))
    row["relevance_tier"], row["topic_tags"] = relevance(row)
    if raw.get("relevance_tier") in ("A", "B", "C"):
        row["relevance_tier"] = raw["relevance_tier"]
        row["topic_tags"] = strings(raw.get("topic_tags"))
    if row["registry"] == "chictr" and row.get("recruiting_raw") == "正在进行":
        row["recruiting"] = "进行中（招募状态未确认）"
    row["missing_fields"] = missing_fields(row)
    return row


def merge(previous, incoming, *, seed=False):
    removed = set(incoming.get("removed_fields", ()))
    incoming = {key: value for key, value in incoming.items() if key != "removed_fields"}
    if previous is None:
        return normalize({**incoming, **dict.fromkeys(removed)}) if removed else incoming
    is_ct = "ctgov_api_v2" in incoming["sources"]
    was_ct = "ctgov_api_v2" in previous["sources"]
    old_date, new_date = previous["last_update"] or "", incoming["last_update"] or ""
    if seed or (was_ct and (not is_ct or old_date > new_date)):
        # A seed or a thinner duplicate can supply gaps in titles/link, plus provenance.
        merged = {**previous, **{k: incoming[k] for k in (*TITLES, "url") if previous[k] is None and incoming[k]}}
    else:
        merged = dict(previous)
        for key, value in incoming.items():
            if value is None or value in ("", []):
                continue
            if isinstance(value, dict) and isinstance(previous.get(key), dict):
                value = {**previous[key], **{field: entry for field, entry in value.items() if entry is not None}}
            merged[key] = value
        merged.update(dict.fromkeys(removed))
        if ("eligibility" in removed or (merged["eligibility"] != previous["eligibility"]
                and not incoming.get("eligibility_text_en"))):
            merged["eligibility_text_en"] = None
    merged["sources"] = sorted(set(previous["sources"] + incoming["sources"]))
    return normalize(merged)


def title(row):
    return row.get("title_zh") or row.get("title_en") or row["trial_id"]
