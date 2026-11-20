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
DOCUMENT_LIMIT = 400
RESULTS_LIMIT = 1500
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
GUIDE_TEXT_FIELDS = ("text", "blockText", "blockContent", "content", "excerpt", "abstract")
TEXT_SECTIONS = re.compile(r"\n\s*\n|(?<=[。！？!?])|(?<=[.])\s+")
QUERY_TERMS = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+")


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
        raise RuleError("unavailable", "现在取不到 EviMed 的证据")
    base, key = settings
    if timeout is None:
        timeout = min(SEARCH_TIMEOUT, ENDPOINT_TIMEOUTS.get(endpoint, SEARCH_TIMEOUT))
    try:
        async with asyncio.timeout(timeout), httpx.AsyncClient(transport=transport, timeout=timeout) as client:
            result = await client.post(f"{base}/review/api/{endpoint}", json=payload,
                                       headers={"Authorization": f"Bearer {key}"})
            if result.status_code == 429:
                raise RuleError("rate_limited", "证据检索请求过多，请稍后再试", retry=True)
            result.raise_for_status()
            envelope = result.json()
            if isinstance(envelope, dict) and envelope.get("code") == 429:
                raise RuleError("rate_limited", "证据检索请求过多，请稍后再试", retry=True)
            if not isinstance(envelope, dict) or envelope.get("code") != 200:
                raise ValueError
            return envelope.get("data")
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise RuleError("unavailable", "EviMed 证据检索超时，请稍后再试", retry=True) from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise RuleError("unavailable", "现在取不到 EviMed 的证据", retry=True) from exc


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
        source = _first(row, "publisher", "guidePublisher", "organization", "journal", "source")
    else:
        title = _first(row, "title", "articleTitle")
        source = _first(row, "journal", "journalTitle", "source", "publisher")
    return {
        "title": title, "source": source,
        "date": _first(row, *dates),
        "url": _link(row),
    }


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _clip(text, limit):
    return text if text is None or len(text) <= limit else text[:limit - 1] + "…"


def _excerpt_terms(query):
    terms = set(QUERY_TERMS.findall(query.casefold()))
    # Chinese questions often have no spaces between the topic and the surrounding words.
    terms.update(term[i:i + 2] for term in tuple(terms) if not term.isascii()
                 for i in range(len(term) - 1))
    return terms


def _passages(row, fields):
    for field in fields:
        for text in _strings(row.get(field)):
            yield from (" ".join(part.split()) for part in TEXT_SECTIONS.split(text) if part.strip())


def _window(text, budget, offset):
    if len(text) <= budget:
        return text
    if budget < 3:
        return ""
    start = max(0, min(offset - budget // 3, len(text) - budget + 2))
    prefix = "…" if start else ""
    end = start + budget - len(prefix) - 1
    return prefix + text[start:end] + "…"


def _compact(rows, kind, query, limit, *, section="all"):
    if kind == "label":
        fields = LABEL_FIELDS.get(section) or tuple(field for names in LABEL_FIELDS.values() for field in names)
    elif kind == "guideline":
        fields = GUIDE_TEXT_FIELDS
    else:
        fields = ("abstract", "excerpt", "text")
    text_key = section if section != "all" else "text"
    terms = _excerpt_terms(query)
    documents = {}
    for index, row in enumerate(rows):
        passages = list(_passages(row, fields))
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
            if passage not in excerpts:
                hay = passage.casefold()
                hits = [(len(term), position) for term in terms if (position := hay.find(term)) >= 0]
                excerpts[passage] = (sum(length for length, _ in hits),
                                     min((position for _, position in hits), default=0))

    output = []
    truncated = len(documents) > limit
    for meta, excerpts in list(documents.values())[:limit]:
        row = {**meta, text_key: ""}
        for field, cap in (("title", 64), ("source", 40), ("date", 24)):
            row[field] = _clip(row[field], cap)
        if _size(row) + 40 > DOCUMENT_LIMIT:
            row["url"] = None
        truncated |= any(value != row[field] for field, value in meta.items())

        ranked = sorted(excerpts, key=lambda text: -excerpts[text][0])
        chosen = ranked[:2] if len(ranked) > 1 and excerpts[ranked[1]][0] else ranked[:1]
        truncated |= len(chosen) < len(ranked)
        budget = DOCUMENT_LIMIT - _size(row) - (4 if len(chosen) == 2 else 0)
        for i, text in enumerate(chosen):
            take = budget // (len(chosen) - i)
            sample = _window(text, take, excerpts[text][1])
            while sample and _size(sample) - 2 > take:
                sample = _window(text, len(sample) - 1, excerpts[text][1])
            truncated |= sample != text
            if sample:
                row[text_key] += ("\n\n" if row[text_key] else "") + sample
                budget -= _size(sample) - 2
        if _size([*output, row]) > RESULTS_LIMIT:
            truncated = True
            break
        output.append(row)
    return output, truncated


async def _research(args, endpoint, kind):
    query, limit = _query(args["query"]), args.get("limit", 5)
    evidence = await _search(endpoint, {"query": query, "count": limit})
    rows, truncated = _compact(_rows(evidence), kind, query, limit)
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
            "say": "检索结果来自说明书索引，请核对现行正式说明书。" if rows else "说明书索引没有返回这一项。"}


async def insurance(patient, args):
    evidence = []
    for row in await _nmpa(args["drug"], timeout=INSURANCE_TIMEOUT):
        fields = {key: value for key, value in row.items()
                  if _key(key) in INSURANCE_KEYS and value not in (None, "", [], {})}
        if fields:
            updated = next((value for key, value in row.items() if _key(key) in UPDATE_KEYS and value), None)
            evidence.append({"drug": row.get("genericNames"), "source_url": row.get("url"),
                             "updated_at": updated, "fields": fields})
    region = args.get("region")
    say = "说明书索引没有提供医保或支付限制信息。"
    if evidence:
        say = "查到了说明书索引中的医保或支付限制字段。当地报销政策请向医保部门核实。"
    return {"data": {"source": "NMPA", "region": region, "results": evidence}, "say": say}


HANDLERS = {"kb_literature": literature, "kb_guideline": guideline, "kb_label": label, "kb_insurance": insurance}
