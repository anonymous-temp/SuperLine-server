"""EviMed evidence retrieval using the documented endpoints."""
import asyncio
import json
import re
from urllib.parse import urlsplit

import httpx

from ..config import CONFIG
from ..ledger import RuleError

transport = None
SEARCH_TIMEOUT = 6.5
ENDPOINT_TIMEOUTS = {"literature": 5.5, "instruction": 3.5}
INSURANCE_TIMEOUT = 8.0
INSURANCE_RESULTS = 6
INSURANCE_SUMMARY_CHARS = 500
LABEL_FIELDS = {
    "indication": ("indication", "indications", "适应症"),
    "dosage": ("dosage", "dosageAndAdministration", "administration", "用法用量"),
    "adverse": ("adverse", "adverseReactions", "sideEffects", "不良反应"),
    "interaction": ("interaction", "interactions", "drugInteractions", "药物相互作用"),
    "contraindication": ("contraindication", "contraindications", "禁忌"),
}
INSURANCE_FIELDS = (
    "insurance", "medicalInsurance", "medicalInsuranceType", "medicalInsuranceCategory", "medicalInsuranceStatus",
    "medicalInsurancePayment", "insuranceType", "insuranceCategory", "insuranceStatus", "insuranceCoverage",
    "insurancePayment", "medicalInsurancePaymentLimit", "medicalInsurancePaymentRestriction",
    "insurancePaymentRestriction", "insurancePaymentLimit", "paymentRestrictions", "paymentRestriction",
    "paymentLimits", "paymentLimit", "reimbursement", "reimbursementRestrictions", "reimbursementStatus",
    "医保", "医保类型", "医保类别", "医保状态", "医保信息", "医保支付限制", "医保支付范围", "支付限制", "医保与支付限制",
)
def _key(name):
    return name.replace("_", "").replace("-", "").casefold()


INSURANCE_KEYS = {_key(key) for key in INSURANCE_FIELDS}
UPDATE_KEYS = {_key(key) for key in ("updatedAt", "updateDate", "updateTime", "revisionDate")}
DOCUMENT_FIELDS = {
    "guideline": ("guideId", "guidelineId", "documentId"),
    "literature": ("doi", "pmid", "id"),
    "label": ("approvalNumber", "approvalNo", "id"),
}
GUIDE_TEXT_FIELDS = ("text", "blockText", "blockContent", "content", "excerpt", "abstract", "introduction")
TEXT_SECTIONS = re.compile(r"\n\s*\n|(?<=[。！？!?])|(?<=[.])\s+")


def _settings():
    try:
        raw = CONFIG.secret("evimed.key")
        if not raw:
            return None
        if raw.startswith("{"):
            values = json.loads(raw)
            base = values.get("base_url") or values.get("base")
            key = values.get("key") or values.get("api_key")
        else:
            base, key = (line.strip() for line in raw.splitlines() if line.strip())
        parsed = urlsplit(base) if isinstance(base, str) else None
        if (parsed and parsed.scheme in ("http", "https") and parsed.hostname and not parsed.username
                and not (parsed.query or parsed.fragment)
                and isinstance(key, str) and key and key.isascii() and not any(c.isspace() for c in key)):
            return base.rstrip("/"), key
    except (OSError, ValueError, TypeError):
        return None
    return None


async def _search(endpoint, payload, *, timeout=None):
    settings = _settings()
    if settings is None:
        raise RuleError("unavailable", "资料暂时查不了。")
    base, key = settings
    if timeout is None:
        timeout = min(SEARCH_TIMEOUT, ENDPOINT_TIMEOUTS.get(endpoint, SEARCH_TIMEOUT))
    try:
        async with asyncio.timeout(timeout), httpx.AsyncClient(transport=transport, timeout=timeout) as client:
            result = await client.post(f"{base}/review/api/{endpoint}", json=payload,
                                       headers={"Authorization": f"Bearer {key}"})
            if result.status_code == 429:
                raise RuleError("rate_limited", "查的人有点多，等会儿再问我。", retry=True)
            result.raise_for_status()
            envelope = result.json()
            if isinstance(envelope, dict) and envelope.get("code") == 429:
                raise RuleError("rate_limited", "查的人有点多，等会儿再问我。", retry=True)
            if not isinstance(envelope, dict) or envelope.get("code") != 200:
                raise ValueError
            return envelope.get("data")
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise RuleError("unavailable", "查得太慢没结果，等会儿再问我。", retry=True) from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise RuleError("unavailable", "资料暂时查不了。", retry=True) from exc


def _query(value):
    value = value.strip()
    if not value:
        raise RuleError("invalid_argument", "请填写检索内容")
    return value


def _rows(response):
    rows = response.get("list", []) if isinstance(response, dict) else response
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _strings(value):
    if isinstance(value, str) and value.strip():
        yield value.strip()
    elif type(value) is int:
        yield str(value)
    elif isinstance(value, list):
        for part in value:
            yield from _strings(part)


def _first(row, *fields):
    for field in fields:
        if values := list(_strings(row.get(field))):
            return "、".join(values)
    return None


def _link(row):
    for key in ("url", "sourceUrl", "guideUrl", "guideLink", "link", "doiUrl", "pdfUrl"):
        urls = row.get(key)
        if isinstance(urls, dict):
            # EviMed literature returns URLs grouped by provider.
            urls = list(urls.values())
        for url in _strings(urls):
            if re.match(r"https?://[^/\s]+", url, re.IGNORECASE):
                return url
    return None


def _metadata(row, kind):
    dates = ("publishedAt", "publicationDate", "publishDate", "guideYear", "publicationYear", "year", "date")
    if kind == "label":
        dates = ("revisionDate", "updateDate", "updatedAt", "updateTime", *dates)
        name = _first(row, "genericNames", "title", "tradeNames", "englishName")
        spec = _first(row, "specifications")
        title = f"{name}（{spec}）" if name and spec else name
        source = _first(row, "enterpriseName", "manufacturer") or "NMPA"
    elif kind == "guideline":
        title = _first(row, "guideTitle", "guidelineTitle", "guideName", "title", "name")
        source = _first(row, "publisher", "guidePublisher", "organization", "formulator", "journal", "source")
    else:
        title = _first(row, "title", "articleTitle")
        source = _first(row, "journal", "journalTitle", "source", "publisher")
    return {
        "title": title, "source": source,
        "date": _first(row, *dates),
        "url": _link(row),
    }


def _passages(row, fields):
    for field in fields:
        for text in _strings(row.get(field)):
            yield from (" ".join(part.split()) for part in TEXT_SECTIONS.split(text) if part.strip())


def _compact(rows, kind, query, limit, *, section="all"):
    if kind == "label":
        fields = LABEL_FIELDS.get(section) or tuple(field for names in LABEL_FIELDS.values() for field in names)
    elif kind == "guideline":
        fields = GUIDE_TEXT_FIELDS
    else:
        fields = ("abstract", "excerpt", "text")
    text_key = section if section != "all" else "text"
    documents = {}
    for index, row in enumerate(rows):
        passages = list(_passages(row, fields))
        if kind == "guideline" and isinstance(blocks := row.get("blocks"), list):
            for block in blocks:
                if isinstance(block, dict):
                    passages.extend(_passages(block, GUIDE_TEXT_FIELDS))
                elif isinstance(block, str) and block.strip():
                    passages.append(block.strip())
        if kind == "label" and section != "all" and not passages:
            continue
        meta = _metadata(row, kind)
        if not passages and not meta["title"]:
            continue
        identity = _first(row, *DOCUMENT_FIELDS[kind])
        fallback = (meta["title"], meta["source"], meta["date"])
        key = ("id", identity.casefold()) if identity else (
            ("url", meta["url"].split("#")[0]) if meta["url"] else
            ("metadata", fallback) if meta["title"] else ("row", index))
        doc, excerpts = documents.setdefault(key, (meta, {}))
        for field, value in meta.items():
            if not doc[field] and value:
                doc[field] = value
        for passage in passages:
            excerpts.setdefault(passage, None)

    # Whole documents in the source's order: which passage answers the question is the model's reading, so nothing
    # is ranked by query words or cut to a character budget. `limit` (the model's own argument) bounds the count.
    output = [{**meta, text_key: "\n\n".join(excerpts)} for meta, excerpts in list(documents.values())[:limit]]
    return output, len(documents) > limit


async def _research(args, endpoint, kind):
    query, limit = _query(args["query"]), args.get("limit", 5)
    evidence = await _search(endpoint, {"query": query, "count": limit})
    rows = (_rows(evidence["guides"]) if kind == "guideline" and isinstance(evidence, dict) and "guides" in evidence
            else _rows(evidence))
    rows, truncated = _compact(rows, kind, query, limit)
    results = {"list": rows}
    if isinstance(evidence, dict) and type(evidence.get("total")) is int:
        results["total"] = evidence["total"]
    return {"data": {"source": "EviMed", "results": results, "truncated": truncated}}


async def literature(patient, args):
    return await _research(args, "literature", "literature")


async def guideline(patient, args):
    return await _research(args, "guide-block", "guideline")


async def _nmpa(drug, *, timeout=None):
    response = await _search("instruction", {"query": _query(drug), "count": 5, "source": ["nmpa"]}, timeout=timeout)
    return _rows(response.get("nmpa")) if isinstance(response, dict) else []


async def label(patient, args):
    drug = _query(args["drug"])
    rows, truncated = _compact(await _nmpa(drug), "label", drug, 5, section=args.get("section", "all"))
    return {"data": {"source": "NMPA", "results": rows, "truncated": truncated},
            "say": "这是从说明书里查到的，以药盒里最新的说明书为准。" if rows else "说明书里没查到这一项。"}


async def insurance(patient, args):
    """Reimbursement facts from the public web, with their sources.

    It used to read insurance fields of EviMed's drug-label index; on 2026-12-01 that index's `medicalInsurance` field
    held a label's storage line (「30 ℃ 以下保存」) for osimertinib, so a reimbursement answer could be a storage line.
    The national reimbursement list and its notices are public pages, so the lookup goes to the open web through
    DeepSeek's search with the server's key, and every result carries its site and date.
    """
    from ..integrations import deepseek_tools
    from ..integrations.base import Unavailable

    drug = _query(args["drug"])
    region = (args.get("region") or "").strip()
    query = f"{drug} 国家医保药品目录 报销" + (f" {region}" if region else "")
    try:
        rows = await deepseek_tools.search(query[:deepseek_tools.SEARCH_MAX_QUERY], INSURANCE_RESULTS)
    except Unavailable as exc:
        raise RuleError("unavailable", "医保资料暂时查不了，等会儿再问我。", retry=True) from exc
    results = [{**row, "summary": row["summary"][:INSURANCE_SUMMARY_CHARS]} for row in rows]
    say = ("这是网上公开的医保资料，带出处和日期；具体能报多少、要什么条件，以国家医保局和当地医保部门公布的为准。"
           if results else "网上没查到这个药的医保资料。")
    return {"data": {"source": "web", "query": query, "region": region or None, "results": results}, "say": say}


HANDLERS = {"kb_literature": literature, "kb_guideline": guideline, "kb_label": label, "kb_insurance": insurance}
