"""ClinicalTrials.gov API v2 and EviMed registry search."""
import asyncio
from collections import Counter
import re
import time

import httpx

from .records import dump, normalize, registry_date, string, trial_id

CT_URL = "https://clinicaltrials.gov/api/v2/studies"
EVIMED_URL = "https://www.evimed.com/api-evimed/medicine-api/ai-api/review/api/clinical-trial"
CT_QUERIES = (
    "prostate cancer", "prostatectomy incontinence", "post-prostatectomy urinary incontinence",
    "prostate cancer androgen deprivation therapy", "prostate cancer adjuvant", "biochemical recurrence prostate",
    "prostate cancer radiotherapy", "rezvilutamide", "triptorelin prostate", "prostate cancer radical prostatectomy",
    "pelvic floor muscle training prostatectomy", "high-risk localized prostate cancer",
    "prostate cancer androgen receptor inhibitor", "prostate cancer erectile dysfunction rehabilitation",
    "prostate cancer quality of life exercise",
)
EVIMED_QUERIES = (
    "前列腺癌", "前列腺癌 根治术后", "前列腺癌术后尿失禁", "前列腺癌 内分泌治疗", "前列腺癌 去势抵抗",
    "前列腺癌 生化复发", "前列腺癌 辅助治疗", "前列腺癌 放疗", "前列腺癌 雄激素剥夺", "前列腺切除 盆底肌训练",
    "前列腺癌 PSMA", "前列腺癌 高危", "瑞维鲁胺", "曲普瑞林 前列腺癌",
    "prostate cancer", "prostatectomy incontinence", "prostate cancer androgen deprivation",
)
RECRUITING = {"RECRUITING": "招募中", "NOT_YET_RECRUITING": "尚未招募", "ENROLLING_BY_INVITATION": "邀请入组",
              "ACTIVE_NOT_RECRUITING": "进行中（不再招募）", "COMPLETED": "已完成", "TERMINATED": "已终止",
              "WITHDRAWN": "已撤回", "SUSPENDED": "已暂停", "UNKNOWN": "状态未知",
              "AVAILABLE": "可申请", "NO_LONGER_AVAILABLE": "不再开放", "TEMPORARILY_NOT_AVAILABLE": "暂不开放",
              "APPROVED_FOR_MARKETING": "已获准上市", "WITHHELD": "暂缓公开"}
ACTIVE = {"RECRUITING", "NOT_YET_RECRUITING", "ENROLLING_BY_INVITATION", "ACTIVE_NOT_RECRUITING"}
CHI_STATUS = {"正在进行": "进行中（招募状态未确认）", "尚未开始": "尚未招募", "尚未招募": "尚未招募",
              "招募中": "招募中", "结束": "已完成", "已完成": "已完成", "终止": "已终止"}
CHI_ACTIVE = {"正在进行", "尚未开始", "尚未招募", "招募中"}
PHASE = {"NA": "不适用", "EARLY_PHASE1": "早期1期", **{f"PHASE{i}": f"{i}期" for i in range(1, 5)}}
MASKING = {"NONE": "开放标签", "SINGLE": "单盲", "DOUBLE": "双盲", "TRIPLE": "三盲", "QUADRUPLE": "四盲"}
ROLES = {"EXPERIMENTAL": "experimental", "ACTIVE_COMPARATOR": "control", "PLACEBO_COMPARATOR": "control",
         "SHAM_COMPARATOR": "control", "NO_INTERVENTION": "control"}
def date_of(module, field):
    return (module.get(field) or {}).get("date")


def _contact(row, site=None):
    return {"name": row.get("name"), "phone": row.get("phone"), "email": row.get("email"),
            "role": row.get("role"), **({"site": site} if site else {})}


def _endpoints(rows):
    return [f"{o['measure']} （{o['timeFrame']}）" if o.get("timeFrame") else o["measure"]
            for o in rows if string(o.get("measure"))]


def ct_record(study):
    protocol = study["protocolSection"]
    identity, status = protocol["identificationModule"], protocol["statusModule"]
    tid = trial_id(identity["nctId"])
    if not tid.startswith("NCT") or not string(status.get("overallStatus")):
        raise ValueError("invalid ClinicalTrials.gov record")
    sponsor = protocol.get("sponsorCollaboratorsModule", {})
    design = protocol.get("designModule", {})
    design_info = design.get("designInfo", {})
    arms = protocol.get("armsInterventionsModule", {})
    outcomes = protocol.get("outcomesModule", {})
    eligibility = protocol.get("eligibilityModule", {})
    locations = protocol.get("contactsLocationsModule", {})
    conditions = protocol.get("conditionsModule", {})
    sites = locations.get("locations") or []
    china = [s for s in sites if str(s.get("country", "")).casefold() == "china"]
    contacts = [_contact(c) for c in locations.get("centralContacts") or []]
    contacts.extend(_contact(c, site.get("facility")) for site in china for c in site.get("contacts") or [])
    pi = (sponsor.get("responsibleParty") or {}).get("investigatorFullName")
    for person in locations.get("overallOfficials") or []:
        if person.get("role") == "PRINCIPAL_INVESTIGATOR" and person.get("name"):
            pi = person["name"]
            if person.get("affiliation"):
                pi += f" ({person['affiliation']})"
            break
    allocation = design_info.get("allocation")
    mask = (design_info.get("maskingInfo") or {}).get("masking")
    raw_status = status.get("overallStatus")
    eligibility_raw = eligibility.get("eligibilityCriteria")
    removed = []
    if "eligibilityCriteria" in eligibility and not string(eligibility_raw):
        removed.append("eligibility")
    if "locations" in locations and not china:
        removed.append("sites")
    if {"centralContacts", "locations"} <= locations.keys() and not contacts:
        removed.append("contacts")
    row = normalize({
        "trial_id": tid, "url": f"https://clinicaltrials.gov/study/{tid}",
        "title_en": identity.get("officialTitle") or identity.get("briefTitle"),
        "brief_title_en": identity.get("briefTitle"),
        "phase": "/".join(PHASE.get(p, p) for p in design.get("phases") or []),
        "design": {"randomized": {"RANDOMIZED": True, "NON_RANDOMIZED": False}.get(allocation),
                   "multicenter": len(sites) > 1 if sites else None, "masking": MASKING.get(mask, mask),
                   "allocation": allocation, "model": design_info.get("interventionModel"),
                   "purpose": design_info.get("primaryPurpose"), "study_type": design.get("studyType")},
        "arms": [{"name": row.get("label"), "role": ROLES.get(row.get("type")),
                  "intervention": "; ".join(row.get("interventionNames") or []), "description": row.get("description"),
                  "registry_role": row.get("type")}
                 for row in arms.get("armGroups") or []],
        "primary_endpoints": _endpoints(outcomes.get("primaryOutcomes") or []),
        "secondary_endpoints": _endpoints(outcomes.get("secondaryOutcomes") or []),
        "enrollment": (design.get("enrollmentInfo") or {}).get("count"),
        "start_date": date_of(status, "startDateStruct"), "completion_date": date_of(status, "completionDateStruct"),
        "last_update": date_of(status, "lastUpdatePostDateStruct"),
        "sites": [{"name": s.get("facility"), "city": s.get("city"), "province": s.get("state"),
                   "status": s.get("status")} for s in china],
        "sponsor": (sponsor.get("leadSponsor") or {}).get("name"), "pi": pi, "contacts": contacts,
        "recruiting": RECRUITING.get(raw_status), "recruiting_raw": raw_status,
        "eligibility_text_en": eligibility_raw,
        "eligibility_meta": {"sex": eligibility.get("sex"), "min_age": eligibility.get("minimumAge"),
                             "max_age": eligibility.get("maximumAge"), "healthy": eligibility.get("healthyVolunteers")},
        "registered": date_of(status, "studyFirstSubmitDateStruct"), "sources": ["ctgov_api_v2"],
        "conditions": conditions.get("conditions"), "keywords": conditions.get("keywords"),
        "china_site_count": len(china) if "locations" in locations else None,
    })
    if removed:
        row["removed_fields"] = removed
    return row


def evimed_record(row, registry):
    tid = trial_id(row.get("registrationNo"))
    if (registry == 0) != tid.startswith("ChiCTR") or tid.startswith("SLT-"):
        raise ValueError("registry does not match registration number")
    title = string(row.get("title"))
    raw_status = row.get("status")
    label = CHI_STATUS.get(raw_status) if registry == 0 else RECRUITING.get(str(raw_status).upper().replace(" ", "_"))
    return normalize({
        "trial_id": tid, "url": row.get("url"),
        "title_zh": title if title and re.search(r"[\u3400-\u9fff]", title) else None,
        "title_en": title if title and not re.search(r"[\u3400-\u9fff]", title) else None,
        "phase": row.get("phase"), "enrollment": row.get("sampleSize"), "sponsor": row.get("primarySponsor"),
        "design": {"study_type": row.get("studyType")},
        "recruiting": label, "recruiting_raw": raw_status,
        "registered": registry_date(row.get("registrationDate")), "conditions": row.get("conditions"),
        "sources": ["evimed_chictr" if registry == 0 else "evimed_ctgov"],
    })


def prostate_related(row):
    return re.search(r"prostat|前列腺", dump([row.get(k) for k in ("title_en", "title_zh", "conditions", "keywords")]), re.I)


class RateLimit:
    def __init__(self, per_second):
        self.interval = 1 / per_second
        self.next_at = 0.0

    async def __call__(self):
        await asyncio.sleep(max(self.next_at - time.monotonic(), 0))
        self.next_at = time.monotonic() + self.interval


class RegistryClient:
    def __init__(self, http, evimed_key, *, ct_url=CT_URL, evimed_url=EVIMED_URL,
                 ct_queries=CT_QUERIES, evimed_queries=EVIMED_QUERIES, ct_slot=None, evimed_slot=None):
        self.http, self.evimed_key = http, evimed_key
        self.ct_url, self.evimed_url = ct_url, evimed_url
        self.ct_queries, self.evimed_queries = ct_queries, evimed_queries
        self.ct_slot, self.evimed_slot = ct_slot or RateLimit(3), evimed_slot or RateLimit(2)

    async def ct_updates(self, since, ids):
        found, errors = {}, Counter()
        for term in self.ct_queries:
            params = {"query.term": term, "query.locn": "China", "pageSize": 100, "format": "json"}
            if since:
                params["filter.advanced"] = f"AREA[LastUpdatePostDate]RANGE[{since},MAX]"
            else:
                params["filter.overallStatus"] = "|".join(sorted(ACTIVE))
            tokens = set()
            while True:
                await self.ct_slot()
                try:
                    response = await self.http.get(self.ct_url, params=params)
                    response.raise_for_status()
                    data = response.json()
                    studies = data["studies"]
                    if not isinstance(studies, list):
                        raise ValueError("invalid study list")
                    token = data.get("nextPageToken")
                    if token is not None and (not isinstance(token, str) or token in tokens):
                        raise ValueError("invalid pagination")
                except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
                    errors["ctgov:query"] += 1
                    break
                for study in studies:
                    try:
                        row = ct_record(study)
                        tid = row["trial_id"]
                        if tid in ids or (row["china_site_count"] and row["recruiting_raw"] in ACTIVE and prostate_related(row)):
                            if tid not in found or (row["last_update"] or "") >= (found[tid]["last_update"] or ""):
                                found[tid] = row
                    except (ValueError, KeyError, TypeError, AttributeError):
                        errors["ctgov:record"] += 1
                if not token:
                    break
                tokens.add(token)
                params["pageToken"] = token
        return found, errors

    async def evimed_updates(self, known):
        found, errors = {}, Counter()
        if not self.evimed_key:
            return found, Counter({"evimed:missing_key": 1})
        for registry in (0, 1):
            for query in self.evimed_queries:
                await self.evimed_slot()
                try:
                    response = await self.http.post(
                        self.evimed_url, headers={"Authorization": f"Bearer {self.evimed_key}"},
                        json={"query": query, "count": 100, "registry": registry})
                    response.raise_for_status()
                    payload = response.json()
                    rows = payload["data"]["list"]
                    if payload["code"] != 200 or not isinstance(rows, list):
                        raise ValueError("invalid EviMed response")
                except (httpx.HTTPError, ValueError, TypeError, KeyError):
                    errors["evimed:query"] += 1
                    continue
                for raw in rows:
                    try:
                        row = evimed_record(raw, registry)
                        if registry == 1 or row["trial_id"] in known or (
                            row["recruiting_raw"] in CHI_ACTIVE and (row["registered"] or "") >= "2019-01-01"
                            and prostate_related(row)
                        ):
                            found[row["trial_id"]] = row
                    except (ValueError, TypeError, AttributeError):
                        errors["evimed:record"] += 1
        return found, errors

    async def ct_details(self, ids):
        rows, errors = [], Counter()
        for tid in ids:
            # EviMed reports ClinicalTrials.gov numbers in lower case ("nct0…"); the registry answers in upper case.
            tid = str(tid).strip().upper()
            await self.ct_slot()
            try:
                response = await self.http.get(f"{self.ct_url}/{tid}")
                response.raise_for_status()
                row = ct_record(response.json())
                if row["trial_id"] != tid:
                    raise ValueError("mismatched registration number")
                if row["china_site_count"] and row["recruiting_raw"] in ACTIVE and prostate_related(row):
                    rows.append(row)
            except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
                errors["ctgov:detail"] += 1
        return rows, errors
