"""ClinicalTrials.gov API v2 and EviMed registry search."""
import asyncio
from datetime import timezone
from email.utils import parsedate_to_datetime
from itertools import batched
from math import isfinite
import re
import time

import httpx

from .diagnostics import BudgetExhausted, Errors, InvalidField, safe_id
from .records import digest, dump, normalize, registry_date, string, trial_id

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


def recruiting_label(value):
    labels = {
        "招募中": "正在招人", "尚未招募": "还没开始招人",
        "尚未开始招募": "还没开始招人", "尚未开始": "还没开始招人",
        "邀请入组": "只接受邀请", "进行中（不再招募）": "在进行，不再招人",
        "状态未知": "状态不清楚", "进行中（招募状态未确认）": "在进行，没写还招不招人",
        "进行中": "在进行，没写还招不招人",
    }
    value = RECRUITING.get(value, value)
    return labels.get(value, value)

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
    if not isinstance(row, dict):
        raise InvalidField("record", "expected an object")
    tid = safe_id(row.get("registrationNo"))
    prefix = "ChiCTR" if registry == 0 else "NCT"
    if not tid or not tid.startswith(prefix):
        raise InvalidField("registrationNo", "expected a registration number from this registry")
    for field in ("title", "status", "phase", "url", "primarySponsor", "studyType", "registrationDate"):
        value = row.get(field)
        if value is not None and not isinstance(value, str):
            raise InvalidField(field, "expected text")
    registered = registry_date(row.get("registrationDate"))
    if string(row.get("registrationDate")) and registered is None:
        raise InvalidField("registrationDate", "expected a registry date")
    count = row.get("sampleSize")
    if count not in (None, "") and not (type(count) is int and count >= 0 or
                                         isinstance(count, str) and re.fullmatch(r"[0-9]{1,9}", count.strip())):
        raise InvalidField("sampleSize", "expected a nonnegative sample size")
    conditions = row.get("conditions")
    if conditions is not None and not (isinstance(conditions, str) or
                                        isinstance(conditions, list) and all(isinstance(c, str) for c in conditions)):
        raise InvalidField("conditions", "expected text or a list of strings")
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
        "registered": registered, "conditions": conditions,
        "sources": ["evimed_chictr" if registry == 0 else "evimed_ctgov"],
    })


def prostate_related(row):
    return re.search(r"prostat|前列腺", dump([row.get(k) for k in ("title_en", "title_zh", "conditions", "keywords")]), re.I)


DETAIL_BATCH_SIZE = 50
MAX_ATTEMPTS = 4
MAX_BACKOFF_S = 30
REFRESH_BUDGET_S = 300
RESPONSE_ERRORS = (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError)


class Budget:
    def __init__(self, seconds=REFRESH_BUDGET_S, *, monotonic=time.monotonic, wall=time.time, sleep=asyncio.sleep):
        self.monotonic, self.wall, self.sleep = monotonic, wall, sleep
        self.deadline = monotonic() + seconds

    def remaining(self):
        remaining = self.deadline - self.monotonic()
        if remaining <= 0:
            raise BudgetExhausted()
        return remaining

    async def wait(self, delay, status=None):
        if delay >= self.deadline - self.monotonic():
            raise BudgetExhausted(status)
        if delay > 0:
            await self.sleep(delay)

    async def call(self, fn, *args, **kwargs):
        timeout = asyncio.timeout(self.remaining())
        try:
            async with timeout:
                return await fn(*args, **kwargs)
        except TimeoutError:
            if timeout.expired():
                raise BudgetExhausted() from None
            raise


def _retry_after(value, now):
    if value is None:
        return None
    value = value.strip()
    try:
        if value.isascii() and value.isdecimal():
            seconds = float(value)
            return seconds if isfinite(seconds) else None
        stamp = parsedate_to_datetime(value)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return max(0, stamp.timestamp() - now)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


class RegistryClient:
    def __init__(self, http, evimed_key, *, ct_url=CT_URL, evimed_url=EVIMED_URL,
                 ct_queries=CT_QUERIES, evimed_queries=EVIMED_QUERIES, ct_slot=None, evimed_slot=None):
        self.http, self.evimed_key = http, evimed_key
        self.ct_url, self.evimed_url = ct_url, evimed_url
        self.ct_queries, self.evimed_queries = ct_queries, evimed_queries
        self.ct_slot, self.evimed_slot = ct_slot, evimed_slot
        self.budget, self.checkpoint = Budget(), {}
        self.deferred = False

    def begin(self, budget, checkpoint):
        # Resume only against the same endpoints and work plan; do not persist credentials.
        plan = digest([self.ct_url, self.ct_queries, self.evimed_url, self.evimed_queries, bool(self.evimed_key)])
        if checkpoint.get("plan") != plan:
            checkpoint.clear()
        checkpoint["plan"] = plan
        self.budget, self.checkpoint = budget, checkpoint
        self.deferred = False

    async def _request(self, group, work, errors, send, *, tid=None, **kwargs):
        source = group.split(":", 1)[0]
        ct = source == "ctgov"
        slot = self.ct_slot if ct else self.evimed_slot
        pace = self.checkpoint.setdefault(source + "_pace", {})
        for attempt in range(work.get("attempts", 0), MAX_ATTEMPTS):
            await self.budget.wait(pace.get("ready", 0) - self.budget.wall(), pace.get("status"))
            if slot is not None:
                await self.budget.call(slot)
            error = None
            response = None
            try:
                response = await self.budget.call(send, **kwargs)
                response.raise_for_status()
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                error = exc
            except httpx.HTTPStatusError as exc:
                error = exc
            status = response.status_code if response is not None else None
            throttled = ct and status == 429
            if ct:
                strikes = pace.get("strikes", 0)
                if throttled:
                    strikes = min(4, strikes + 1)
                elif error is None:
                    strikes = max(0, strikes - 1)
                pace["strikes"] = strikes
            base = 0 if slot is not None else (2 ** pace.get("strikes", 0) / 3 if ct else 0.5)
            retryable = error is not None and (status is None or 500 <= status <= 599 or throttled)
            delay = base
            if retryable:
                now = self.budget.wall()
                advertised = _retry_after(response.headers.get("Retry-After"), now) if ct and response is not None else None
                if attempt + 1 < MAX_ATTEMPTS or advertised is not None or throttled:
                    delay = max(base, advertised if advertised is not None else min(MAX_BACKOFF_S, 2 ** attempt))
            pace.update(ready=self.budget.wall() + delay, status=status if retryable else None)
            if error is None:
                work.pop("attempts", None)
                return response.json()
            if not retryable or attempt + 1 == MAX_ATTEMPTS:
                work.pop("attempts", None)
                raise error
            work["attempts"] = attempt + 1
            errors.record(group, error, tid=tid, terminal=False)

    def _work(self, group, key):
        return self.checkpoint.setdefault(group, {}).setdefault(key, {})

    def _defer(self, errors, group, error, tid=None):
        self.deferred = True
        errors.record(group, error, tid=tid)

    async def _ct_pages(self, group, key, params, accept, *, requested=()):
        work = self._work(group, key)
        rows = work.setdefault("rows", {})
        tokens = work.setdefault("tokens", [])
        remaining = set(work.get("remaining", requested))
        errors = Errors(work.get("diagnostics"))
        tid = requested[0] if len(requested) == 1 else None
        if work.get("done"):
            return rows, errors

        while True:
            try:
                page = await self._request(group, work, errors, self.http.get, tid=tid, url=self.ct_url,
                                           params={**params, **({"pageToken": tokens[-1]} if tokens else {})})
                studies = page["studies"]
                token = page.get("nextPageToken")
                if not isinstance(studies, list):
                    raise InvalidField("studies", "expected a list")
                if token is not None and (not isinstance(token, str) or token in tokens):
                    raise InvalidField("nextPageToken", "expected a new page token")
            except BudgetExhausted as exc:
                work["diagnostics"] = errors.checkpoint()
                self._defer(errors, group, exc, tid)
                return rows, errors
            except RESPONSE_ERRORS as exc:
                errors.record(group, exc, tid=tid)
                break

            usable = not studies and not requested
            for study in studies:
                identity = _ct_id(study)
                try:
                    if requested:
                        if identity not in requested:
                            raise InvalidField("nctId", "expected a requested registration number")
                        remaining.discard(identity)
                    row = ct_record(study)
                    usable = True
                    if accept(row):
                        _latest(rows, row)
                except RESPONSE_ERRORS as exc:
                    errors.record("ctgov:detail_record" if requested else "ctgov:record", exc, tid=identity)
            errors.successes += usable
            if not token:
                for missing in sorted(remaining):
                    errors.record("ctgov:detail_missing", kind="missing_id", tid=missing)
                break
            tokens.append(token)
            work.update(remaining=sorted(remaining), diagnostics=errors.checkpoint())
        work.update(done=True, diagnostics=errors.checkpoint())
        return rows, errors

    async def ct_updates(self, since, ids):
        found, errors = {}, Errors()
        for term in self.ct_queries:
            params = {"query.term": term, "query.locn": "China", "pageSize": 100, "format": "json"}
            if since:
                params["filter.advanced"] = f"AREA[LastUpdatePostDate]RANGE[{since},MAX]"
            else:
                params["filter.overallStatus"] = "|".join(sorted(ACTIVE))
            rows, failures = await self._ct_pages("ctgov:query", term, params,
                                                  lambda row: row["trial_id"] in ids or _eligible_ct(row))
            for row in rows.values():
                _latest(found, row)
            errors.absorb(failures)
            if "budget_exhausted" in failures.counts.get("ctgov:query", {}):
                break
        return found, errors

    async def evimed_updates(self, known):
        found, errors = {}, Errors()
        if not self.evimed_key:
            errors.record("evimed:missing_key", kind="missing_key")
            return found, errors
        for registry in (0, 1):
            for query in self.evimed_queries:
                work = self._work("evimed:query", dump([registry, query]))
                if work.get("done"):
                    found.update(work["rows"])
                    errors.absorb(Errors(work["diagnostics"]))
                    continue
                rows, result = {}, Errors(work.get("diagnostics"))
                try:
                    payload = await self._request(
                        "evimed:query", work, result, self.http.post, url=self.evimed_url,
                        headers={"Authorization": f"Bearer {self.evimed_key}"},
                        json={"query": query, "count": 100, "registry": registry})
                    raw_rows = payload["data"]["list"]
                    if payload["code"] != 200:
                        raise InvalidField("code", "expected a successful EviMed application status")
                    if not isinstance(raw_rows, list):
                        raise InvalidField("data.list", "expected a list")
                except BudgetExhausted as exc:
                    work["diagnostics"] = result.checkpoint()
                    errors.absorb(result)
                    self._defer(errors, "evimed:query", exc)
                    return found, errors
                except RESPONSE_ERRORS as exc:
                    result.record("evimed:query", exc)
                else:
                    result.successes += not raw_rows
                    for raw in raw_rows:
                        try:
                            row = evimed_record(raw, registry)
                            result.successes = 1
                            if registry == 1 or row["trial_id"] in known or (
                                row["recruiting_raw"] in CHI_ACTIVE and (row["registered"] or "") >= "2019-01-01"
                                and prostate_related(row)
                            ):
                                rows[row["trial_id"]] = row
                        except RESPONSE_ERRORS as exc:
                            tid = raw.get("registrationNo") if isinstance(raw, dict) else None
                            result.record("evimed:record", exc, tid=tid)
                work.update(done=True, rows=rows, diagnostics=result.checkpoint())
                found.update(rows)
                errors.absorb(result)
        return found, errors

    async def ct_details(self, ids):
        found, errors = {}, Errors()
        canonical = {}
        for raw in ids:
            tid = safe_id(raw)
            if tid and tid.startswith("NCT"):
                canonical[tid] = None
            else:
                errors.record("ctgov:detail_record", InvalidField("nctId", "expected an NCT registration number"))
        for batch in batched(canonical, DETAIL_BATCH_SIZE):
            key = ",".join(batch)
            rows, failures = await self._ct_pages(
                "ctgov:detail", key, {"filter.ids": key, "pageSize": len(batch), "format": "json"},
                _eligible_ct, requested=batch)
            found.update(rows)
            errors.absorb(failures)
            if "budget_exhausted" in failures.counts.get("ctgov:detail", {}):
                break
        return list(found.values()), errors


def _ct_id(study):
    try:
        return safe_id(study["protocolSection"]["identificationModule"]["nctId"])
    except (KeyError, TypeError):
        return None


def _eligible_ct(row):
    return row["china_site_count"] and row["recruiting_raw"] in ACTIVE and prostate_related(row)


def _latest(rows, row):
    tid = row["trial_id"]
    if tid not in rows or (row["last_update"] or "") >= (rows[tid]["last_update"] or ""):
        rows[tid] = row
