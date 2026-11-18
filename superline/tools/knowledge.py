"""EviMed evidence retrieval using the documented endpoints."""
import asyncio
import json
from urllib.parse import urlsplit

import httpx

from ..config import CONFIG
from ..ledger import RuleError

transport = None
SEARCH_TIMEOUT = 8.0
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
IDENTITY = ("genericNames", "englishName", "tradeNames", "enterpriseName", "specifications", "url")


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


async def _search(endpoint, payload):
    settings = _settings()
    if settings is None:
        raise RuleError("unavailable", "现在取不到 EviMed 的证据")
    base, key = settings
    try:
        async with asyncio.timeout(SEARCH_TIMEOUT), httpx.AsyncClient(transport=transport, timeout=SEARCH_TIMEOUT) as client:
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
    except (TimeoutError, httpx.HTTPError, ValueError) as exc:
        raise RuleError("unavailable", "现在取不到 EviMed 的证据", retry=True) from exc


def _query(value):
    value = value.strip()
    if not value:
        raise RuleError("invalid_argument", "请填写检索内容")
    return value


async def literature(patient, args):
    evidence = await _search("literature", {"query": _query(args["query"]), "count": args.get("limit", 5)})
    return {"data": {"source": "EviMed", "results": evidence}}


async def guideline(patient, args):
    evidence = await _search("guide-block", {"query": _query(args["query"]), "count": args.get("limit", 5)})
    return {"data": {"source": "EviMed", "results": evidence}}


async def _nmpa(drug):
    response = await _search("instruction", {"query": _query(drug), "count": 5, "source": ["nmpa"]})
    rows = response.get("nmpa", []) if isinstance(response, dict) else []
    if isinstance(rows, dict):
        rows = rows.get("list", [])
    return [item for item in rows if isinstance(item, dict)] if isinstance(rows, list) else []


async def label(patient, args):
    rows = await _nmpa(args["drug"])
    section = args.get("section", "all")
    if section != "all":
        names = IDENTITY + LABEL_FIELDS[section]
        rows = [{key: row[key] for key in names if key in row} for row in rows
                if any(row.get(key) for key in LABEL_FIELDS[section])]
    return {"data": {"source": "NMPA", "results": rows},
            "say": "检索结果来自说明书索引，请核对现行正式说明书。" if rows else "说明书索引没有返回这一项。"}


async def insurance(patient, args):
    evidence = []
    for row in await _nmpa(args["drug"]):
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
