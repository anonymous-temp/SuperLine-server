"""C2 · Frontier feed: platform adapter, fake adapter, poller, relevance, rewrite, push pacing.

See docs/contracts/07-integrations.md (C2) and platform-routes.md. Everything that talks to the
network is injectable (httpx transports) so tests run offline.
"""
from __future__ import annotations

import asyncio
import os
import hashlib
import json
import logging
import re
import time
import unicodedata
import uuid
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .. import bus, clock, db, ids
from ..config import CONFIG
from .base import Unavailable, response_object

log = logging.getLogger("superline.frontier")

TERMS = json.loads(Path(__file__).with_name("frontier_terms.json").read_text(encoding="utf-8"))
W = TERMS["weights"]
_POPULATION_PROFILE = {
    "drugs": [drug["key"] for drug in TERMS["drugs"]],
    "classes": list(TERMS["classes"]),
    "continence": True,
    "phase": "辅助治疗",
    "stage": "III",
}
DEEPSEEK_URL = "https://api.deepseek.com/v1/chat/completions"
LIVE_PATIENTS = ["P000043"]
DAILY_CAP = 1
QUIET_START = (22, 0)
QUIET_END = (7, 30)
LESS_DAYS = 14
POLL_INTERVAL = 30 * 60
FEED_DAYS = 30
SEARCH_TIMEOUT = float(os.environ.get("SUPERLINE_NEWS_SEARCH_TIMEOUT_S", "6.0"))  # 2.65 s timed out on the lab (eval-3)
MODEL_TIMEOUT = 8.0
SEARCH_CONCURRENCY = 5
INTEREST_TIMEOUT = 2.0

# --------------------------------------------------------------------------- normalisation

def _parse_dt(s) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=clock.TZ)
    return d.astimezone(clock.TZ)


def normalize_item(raw: dict) -> dict:
    """Platform card -> contract item {item_id, title, summary, url, source, published_at, topics, language}."""
    if not isinstance(raw, dict) or type(raw.get("id")) not in (str, int) or raw["id"] == "":
        raise Unavailable("frontier item is missing its id")
    for key in ("titleZh", "title", "titleRaw", "summary", "abstractZh", "abstract", "url", "sourceType", "lang",
                "publishedAt", "timelineAt", "evidenceType"):
        if raw.get(key) is not None and not isinstance(raw[key], str):
            raise Unavailable("frontier item has invalid text fields")
    for key in ("tags", "specialties"):
        collection = raw.get(key)
        if collection is not None and (not isinstance(collection, list) or not all(
            isinstance(t, dict) and all(t.get(f) is None or isinstance(t[f], str)
                                        for f in ("name", "slug", "label", "key")) for t in collection
        )):
            raise Unavailable("frontier item has invalid topics")
    src = raw.get("source")
    src_name = src.get("name") if isinstance(src, dict) else (src or "")
    if src_name is not None and not isinstance(src_name, str):
        raise Unavailable("frontier item has an invalid source")
    topics = [t.get("name") or t.get("slug") for t in raw.get("tags") or [] if isinstance(t, dict)]
    topics += [t.get("label") or t.get("key") for t in raw.get("specialties") or [] if isinstance(t, dict)]
    pub = _parse_dt(raw.get("publishedAt") or raw.get("timelineAt"))
    return {
        "item_id": "fr:" + str(raw["id"]),
        "title": raw.get("titleZh") or raw.get("title") or raw.get("titleRaw") or "",
        "summary": raw.get("summary") or "",
        "abstract": raw.get("abstractZh") or raw.get("abstract"),
        "url": raw.get("url") or "",
        "source": src_name or raw.get("sourceType") or "",
        "published_at": clock.real.iso(pub) if pub else None,
        "topics": [t for t in topics if t],
        "tags": [t.get("slug") for t in raw.get("tags") or [] if isinstance(t, dict) and t.get("slug")],
        "language": raw.get("lang") or "zh",
        "evidence_type": raw.get("evidenceType"),
        "title_raw": raw.get("titleRaw"),
        "source_type": raw.get("sourceType"),
        "event_id": raw.get("eventId") or raw.get("event_id"),
        "study_id": raw.get("studyId") or raw.get("study_id"),
        "doi": raw.get("doi"),
    }


# --------------------------------------------------------------------------- adapters

class PlatformAdapter:
    """Reads the platform's frontier API with the dedicated account (cookie session, 7 days)."""
    SESSION_TTL = 7 * 24 * 3600 - 3600

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None, account: dict | None = None):
        self._transport = transport
        self._account = account
        self._client: httpx.AsyncClient | None = None
        self._login_at = 0.0
        self._lock = asyncio.Lock()
        self.request_count = 0

    def _acct(self) -> dict:
        if self._account is None:
            raw = CONFIG.secret("platform-account.json")
            if not raw:
                raise Unavailable("platform account missing")
            self._account = json.loads(raw)
        return self._account

    def _new_client(self) -> httpx.AsyncClient:
        base = self._acct()["base"].rstrip("/")
        return httpx.AsyncClient(base_url=base, transport=self._transport, timeout=30.0, follow_redirects=False)

    async def _login(self) -> None:
        if self._client is not None:
            await self._client.aclose()
        self._client = self._new_client()
        a = self._acct()
        r = await self._send("POST", "/api/auth/login", json={"username": a["username"], "password": a["password"]}, auth=False)
        if r.status_code != 200:
            raise Unavailable(f"login failed: {r.status_code}")
        response_object(r)
        self._login_at = time.time()

    async def _send(self, method: str, path: str, auth: bool = True, **kw) -> httpx.Response:
        self.request_count += 1
        headers = {"X-Request-Id": "sl-" + uuid.uuid4().hex[:16], "Accept": "application/json"}
        try:
            r = await self._client.request(method, path, headers=headers, **kw)
        except httpx.HTTPError as e:
            raise Unavailable(f"platform unreachable: {type(e).__name__}") from e
        rid = r.headers.get("X-Open-Science-Request-Id")
        if rid:
            log.info("platform %s %s -> %s rid=%s", method, path.split("?")[0], r.status_code, rid)
        return r

    async def _get(self, path: str, params: dict | None = None) -> dict:
        async with self._lock:
            if self._client is None or time.time() - self._login_at > self.SESSION_TTL:
                await self._login()
            r = await self._send("GET", path, params=params)
            if r.status_code == 401:
                await self._login()
                r = await self._send("GET", path, params=params)
        if r.status_code != 200:
            raise Unavailable(f"platform answered {r.status_code}")
        return response_object(r)

    async def _items(self, extra: dict, limit: int) -> list[dict]:
        params = {"view": "all", "by": "published", "window": "30d", "limit": min(limit, 50), **extra}
        data = await self._get("/api/frontier/items", params)
        items = data.get("items")
        if not isinstance(items, list):
            raise Unavailable("frontier response is missing its items list")
        return [normalize_item(item) for item in items]

    async def recent(self, since: datetime | None, limit: int = 200) -> list[dict]:
        passes = [{"tag": "prostatic-neoplasms"}, {"tag": "urinary-incontinence"}, {"specialty": "urology"},
                  {"q": "盆底", "sort": "relevance"}, {"q": "雄激素剥夺", "sort": "relevance"},
                  {"q": "前列腺癌术后", "sort": "relevance"}]
        raws: list[dict] = []
        ok = 0
        err: Unavailable | None = None
        for p in passes:
            try:
                raws += await self._items(p, 50)
                ok += 1
            except Unavailable as e:
                err = e
        if ok == 0 and err:
            raise err
        out = _dedupe(raws)
        if since:
            out = [i for i in out if not i["published_at"] or _parse_dt(i["published_at"]) >= since]
        return out[:limit]

    async def search(self, query: str, limit: int = 10) -> list[dict]:
        raws = await self._items({"q": query, "sort": "relevance"}, limit)
        return _dedupe(raws)[:limit]

    async def detail(self, item_id: str) -> dict:
        data = await self._get("/api/frontier/items/" + item_id.removeprefix("fr:"))
        it = data.get("item")
        if not isinstance(it, dict) or any(it.get(key) is not None and not isinstance(it[key], str)
                                          for key in ("abstractZh", "abstract", "lead", "brief")):
            raise Unavailable("frontier item detail has an unexpected shape")
        return {"abstract": it.get("abstractZh") or it.get("abstract") or "", "lead": it.get("lead") or "", "brief": it.get("brief") or ""}

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


def _dedupe(items: list[dict]) -> list[dict]:
    seen_id: set[str] = set()
    seen_key: set[str] = set()
    out = []
    for i in items:
        key = (i.get("url") or "").split("#")[0] or re.sub(r"\W+", "", (i.get("title") or "").lower())
        if i["item_id"] in seen_id or key in seen_key:
            continue
        seen_id.add(i["item_id"])
        seen_key.add(key)
        out.append(i)
    return out


RESEARCH_FILTERS = {
    "preclinical": r"临床前|\b(?:preclinical|pre-clinical)\b",
    "animal": (r"动物(?:实验|模型|研究)|小鼠|大鼠|裸鼠|斑马鱼|"
               r"\b(?:mice|mouse|murine|rats?|rodents?|animal (?:stud(?:y|ies)|models?|experiments?))\b"),
    "cell": (r"细胞(?:系|株|培养|实验)|体外(?:实验|研究)|类器官|"
             r"\b(?:in vitro|cell (?:lines?|culture)|organoids?)\b"),
    "mechanism": (r"机制|通路|可塑性|tRNA|"
                  r"\b(?:mechanistic|molecular mechanisms?|signaling pathways?|(?:cellular|cell) plasticity)\b"),
}
PRECLINICAL = re.compile("|".join(RESEARCH_FILTERS.values()), re.I)
HUMAN_RESEARCH = re.compile(
    r"人体(?:研究|试验)|\d+\s*(?:例|名)患者|(?:临床|随机|[一二三四ⅠⅡⅢⅣ1-4]期)(?:试验|研究|随访)"
    r"(?:纳入|报告|发现|显示|结果)|患者(?:接受了|已入组)|"
    r"\b(?:in human participants|clinical trial (?:enrolled|found|reported)|"
    r"patients? (?:were|underwent))\b", re.I,
)
EMPTY_NEWS = re.compile(
    r"登记信息未提供(?:摘要|内容|结果|详细信息)?|(?:暂(?:无|未提供)|未提供|无)(?:摘要|内容|研究结果|结果|登记信息|详细信息)|"
    r"暂无|无|[-—–]+|N/?A|not (?:available|provided)|no (?:abstract|summary)(?: available)?", re.I,
)


def _has_news_content(text):
    segments = re.split(r"[。；！？.!?;\n]+", text or "")
    return any(value and not EMPTY_NEWS.fullmatch(value) for part in segments
               if (value := part.strip(" \t：:，,")))


def _clinical_news(item):
    evidence = item.get("evidence_type") or ""
    title = " ".join(item.get(key) or "" for key in ("title", "title_raw"))
    summary = item.get("summary") or ""
    abstract = item.get("abstract") or ""
    evidence_text = " ".join((summary, abstract))
    return (_has_news_content(item.get("title")) and not PRECLINICAL.search(evidence)
            and (not PRECLINICAL.search(title) or HUMAN_RESEARCH.search(title))
            and (not PRECLINICAL.search(evidence_text) or HUMAN_RESEARCH.search(evidence_text))
            and (not summary.strip() or _has_news_content(summary)))


def _authority(item):
    source = " ".join(str(item.get(key) or "") for key in ("source_type", "source")).casefold()
    try:
        host = urlsplit(item.get("url") or "").hostname or ""
    except ValueError:
        host = ""
    if (re.search(r"\b(?:journal|peer.reviewed|pubmed|regulatory|guideline)\b|期刊|杂志|学报(?!道)|监管机构|指南", source)
            or any(kind == "journal" for kind, _, _ in _venues(source))
            or host in {"pubmed.ncbi.nlm.nih.gov", "doi.org", "fda.gov", "www.fda.gov"}):
        return 4
    if (re.search(r"\b(?:conference|congress|registry|university)\b|大会|学会|注册库|大学", source)
            or any(kind == "conference" for kind, _, _ in _venues(source))):
        return 3
    if re.search(r"\b(?:preprint|press release|hospital)\b|预印本|医院", source):
        return 2
    return 1


STUDY_NAMES = {
    "dasl-hicap": r"\bdasl[-–—\s]*hicap\b",
    "arasens": r"\barasens\b",
    "aranote": r"\baranote\b",
    "aramis": r"\baramis\b",
    "arastep": r"\barastep\b",
    "titan": r"\btitan\b",
    "spartan": r"\bspartan\b",
    "atlas": r"\batlas\b",
    "embark": r"\bembark\b",
}
VENUE_NAMES = {
    ("conference", "asco-gu"): r"\basco[ -]*gu\b|asco 泌尿|美国临床肿瘤学会泌尿",
    ("conference", "asco"): r"\basco(?![ -]*gu\b)\b|美国临床肿瘤学会(?!泌尿)",
    ("conference", "esmo"): r"\besmo\b|欧洲肿瘤内科学会",
    ("conference", "astro"): r"\bastro\b|美国放射肿瘤学会",
    ("conference", "eau"): r"\beau\b|欧洲泌尿外科学会",
    ("journal", "nejm"): r"\bnejm\b|new england journal of medicine|新英格兰医学杂志",
    ("journal", "lancet"): r"\blancet\b|柳叶刀",
    ("journal", "jco"): r"\bjco\b|journal of clinical oncology|临床肿瘤学杂志",
    ("journal", "jama"): r"\bjama\b|美国医学会杂志",
    ("journal", "nature"): r"\bnature\b|《自然》",
    ("journal", "european-urology"): r"european urology|欧洲泌尿科学",
}
VENUE_PATTERNS = [(kind, name, re.compile(pattern, re.ASCII)) for (kind, name), pattern in VENUE_NAMES.items()]
STUDY_PATTERNS = [(name, re.compile(pattern, re.ASCII)) for name, pattern in STUDY_NAMES.items()]
PERCENT = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d+)?)\s*%")
HAZARD_RATIO = re.compile(r"(?:\bhr\b|hazard ratio|风险比)\s*(?:[=:：为]\s*)?(\d+(?:\.\d+)?)")


def _venues(text):
    venues = set()
    for kind, name, pattern in VENUE_PATTERNS:
        for match in pattern.finditer(text):
            nearby = text[max(0, match.start() - 10):match.end() + 10]
            year = re.search(r"\b20\d{2}\b", nearby, re.ASCII) if kind == "conference" else None
            venues.add((kind, name, year[0] if year else None))
    return venues


def _news_keys(item):
    keys = {("item_id", item["item_id"])}
    for key in ("event_id", "study_id", "doi", "url"):
        value = item.get(key)
        if isinstance(value, (int, str)) and (value := str(value).strip().casefold()):
            keys.add((key, value.split("#")[0] if key == "url" else value))
    title = " ".join(item.get(key) or "" for key in ("title", "title_raw"))
    title_text = unicodedata.normalize("NFKC", title).casefold()
    text = " ".join((title_text, *(unicodedata.normalize("NFKC", item.get(key) or "").casefold()
                                  for key in ("summary", "abstract"))))
    drugs = {drug["key"] for drug in TERMS["drugs"] if _hits(title_text, drug["terms"])}
    if not drugs:
        drugs = {drug["key"] for drug in TERMS["drugs"] if _hits(text, drug["terms"])}
    studies = {name for name, pattern in STUDY_PATTERNS if pattern.search(text)}
    metrics = {(kind, float(value)) for kind, pattern in (("percent", PERCENT), ("hr", HAZARD_RATIO))
               for value in (pattern.findall(title_text) or pattern.findall(text))}
    venues = _venues(" ".join((text, str(item.get("source") or "").casefold())))
    titles = [re.sub(r"[\W_]+", "", (item.get(key) or "").casefold()) for key in ("title", "title_raw")]
    return keys, [title for title in titles if title], drugs, studies, metrics, venues


def _same_news(first, second):
    keys, titles, drugs, studies, metrics, venues = first
    other_keys, other_titles, other_drugs, other_studies, other_metrics, other_venues = second
    common_keys = keys & other_keys
    if any(kind != "study_id" for kind, _ in common_keys):
        return True
    same_metric = bool(metrics & other_metrics)
    for unit in ("percent", "hr"):
        values = {value for kind, value in metrics if kind == unit}
        other_values = {value for kind, value in other_metrics if kind == unit}
        if values and other_values and not values & other_values:
            return False
    if studies and other_studies and not studies & other_studies:
        return False
    if common_keys or studies & other_studies:
        return True
    if drugs and drugs == other_drugs and same_metric:
        for kind in ("conference", "journal"):
            left = {(name, year) for category, name, year in venues if category == kind}
            right = {(name, year) for category, name, year in other_venues if category == kind}
            if left and right and not any(a == b and (y == z or not y or not z)
                                          for a, y in left for b, z in right):
                return False
        return True
    return any(
        a == b or (min(len(a), len(b)) >= 15 and min(len(a), len(b)) / max(len(a), len(b)) >= .85
                   and SequenceMatcher(None, a, b, autojunk=False).ratio() >= .88)
        for a in titles for b in other_titles
    )


def _patient_news(patient, items):
    if patient != ids.ZHOU:
        return _dedupe(items)
    ordered = sorted((item for item in items if _clinical_news(item)),
                     key=lambda item: (_authority(item), _has_news_content(item.get("summary")),
                                       item.get("published_at") or "", item["item_id"]), reverse=True)
    groups, seen = [], set()
    for item in ordered:
        item_id = item["item_id"]
        if item_id in seen:
            continue
        seen.add(item_id)
        keys = _news_keys(item)
        for _, previous, related in groups:
            if _same_news(keys, previous):
                related.update({item_id, *item.get("related_ids", ())})
                break
        else:
            groups.append((item, keys, set(item.get("related_ids", ()))))
    return [{**item, "related_ids": sorted(related - {item["item_id"]})} for item, _, related in groups]


# Fixture items: clearly fictional sources under example.org. (id, hours_ago, title, summary, topics, source)
_FIXTURES = [
    ("a01", 5, "瑞维鲁胺用于高危前列腺癌根治术后辅助治疗的随访结果",
     "一项多中心研究随访了前列腺癌根治术后接受瑞维鲁胺辅助治疗的高危患者，报告了无进展生存和常见不良反应。", ["前列腺癌", "泌尿外科"], "泌尿学杂志"),
    ("a02", 9, "三个月缓释曲普瑞林与一个月制剂的睾酮抑制比较",
     "前列腺癌内分泌治疗中，每 84 天一次的双羟萘酸曲普瑞林与每月制剂在睾酮去势率上相近，注射次数更少。", ["前列腺癌", "GnRH"], "内分泌学报"),
    ("a03", 14, "盆底肌训练对前列腺癌根治术后尿失禁恢复的随机试验",
     "随机试验显示，术后早期开始盆底肌训练的患者，三个月时每日用垫量下降更明显。", ["尿失禁", "前列腺癌", "康复"], "康复医学杂志"),
    ("a04", 20, "雄激素剥夺治疗与心血管风险的系统评价",
     "系统评价汇总了前列腺癌雄激素剥夺治疗期间心血管事件的发生情况，合并高血压的患者需要更多随访。", ["前列腺癌", "心血管"], "循证泌尿学"),
    ("a05", 30, "新型雄激素受体抑制剂在非转移性前列腺癌中的疗效综述",
     "综述总结了雄激素受体抑制剂用于局部晚期、非转移性前列腺癌的证据和安全性。", ["前列腺癌", "AR 抑制剂"], "肿瘤学评论"),
    ("a06", 40, "前列腺癌根治术后早期控尿恢复的预测因素",
     "队列研究发现，术前膜部尿道长度和术后第一个月的盆底肌力与一年控尿恢复相关。", ["尿失禁", "前列腺癌"], "泌尿外科年鉴"),
    ("a07", 50, "前列腺特异性膜抗原 PET 在术后复发评估中的价值",
     "PSMA PET 在前列腺癌术后 PSA 升高患者中检出复发灶的比例高于传统影像。", ["前列腺癌", "影像"], "核医学杂志"),
    ("a08", 60, "转移性去势抵抗性前列腺癌的放射性配体治疗新数据",
     "一项研究报告了 177Lu 放射性配体在转移性去势抵抗性前列腺癌中的结果。", ["前列腺癌", "晚期"], "核医学杂志"),
    ("b01", 6, "CDK4/6 抑制剂用于乳腺癌辅助治疗的五年结果", "多中心试验报告了激素受体阳性乳腺癌患者的无病生存。", ["乳腺癌"], "肿瘤学评论"),
    ("b02", 12, "GLP-1 受体激动剂对 2 型糖尿病患者体重的影响", "荟萃分析显示 GLP-1 受体激动剂可降低体重和糖化血红蛋白。", ["糖尿病"], "内分泌学报"),
    ("b03", 18, "新冠加强针在老年人群中的保护效果", "观察性研究比较了不同接种间隔的保护效果。", ["感染"], "公共卫生"),
    ("b04", 24, "人工膝关节置换术后康复路径的比较", "快速康复路径缩短了住院天数。", ["骨科"], "骨科杂志"),
    ("b05", 36, "人工智能辅助肺结节良恶性判断的多中心验证", "模型在外部数据集上的曲线下面积为 0.91。", ["肺癌", "影像"], "影像学杂志"),
    ("b06", 48, "女性压力性尿失禁的吊带手术长期随访", "十年随访显示尿道中段吊带的主观治愈率保持稳定。", ["尿失禁", "女性"], "妇产学杂志"),
    ("b07", 70, "胃癌围手术期化疗方案的 III 期试验", "试验比较了两种围手术期化疗方案的总生存。", ["胃癌"], "肿瘤学评论"),
]


class FakeAdapter:
    """Deterministic in-memory adapter with ~15 fixture items relative to wall time."""

    def _items(self) -> list[dict]:
        now = clock.real.now()
        out = []
        for fid, hours, title, summary, topics, source in _FIXTURES:
            out.append({
                "item_id": "fr:" + fid, "title": title, "summary": summary,
                "url": f"https://example.org/frontier/{fid}", "source": source,
                "published_at": clock.real.iso(now - timedelta(hours=hours)), "topics": topics,
                "tags": [], "language": "zh", "evidence_type": None, "title_raw": None,
            })
        return out

    async def recent(self, since: datetime | None, limit: int = 200) -> list[dict]:
        items = self._items()
        if since:
            items = [i for i in items if _parse_dt(i["published_at"]) >= since]
        return items[:limit]

    async def search(self, query: str, limit: int = 10) -> list[dict]:
        q = [t for t in re.split(r"\s+", query.lower().strip()) if t]
        hits = [i for i in self._items() if not q or any(t in (i["title"] + i["summary"]).lower() for t in q)]
        return hits[:limit]

    async def detail(self, item_id: str) -> dict:
        return {"abstract": "", "lead": "", "brief": ""}


_adapter_override = None


def adapter():
    if _adapter_override is not None:
        return _adapter_override
    from .base import get_frontier
    return get_frontier()


def set_adapter(a) -> None:
    global _adapter_override
    _adapter_override = a


# --------------------------------------------------------------------------- LLM (DeepSeek flash)

_llm_transport: httpx.AsyncBaseTransport | None = None
_llm_calls = 0


def set_llm_transport(t) -> None:
    global _llm_transport
    _llm_transport = t


def llm_call_count() -> int:
    return _llm_calls


async def llm_chat(messages: list[dict], max_tokens: int = 400) -> str:
    global _llm_calls
    key = CONFIG.secret("deepseek.key")
    if not key and _llm_transport is None:
        raise Unavailable("no model key")
    _llm_calls += 1
    body = {"model": "deepseek-flash", "messages": messages, "temperature": 0.2, "max_tokens": max_tokens, "stream": False}
    try:
        async with asyncio.timeout(MODEL_TIMEOUT), httpx.AsyncClient(transport=_llm_transport, timeout=MODEL_TIMEOUT) as c:
            r = await c.post(DEEPSEEK_URL, json=body, headers={"Authorization": f"Bearer {key or 'test'}"})
    except (TimeoutError, httpx.HTTPError) as e:
        raise Unavailable(f"model unreachable: {type(e).__name__}") from e
    if r.status_code != 200:
        raise Unavailable(f"model answered {r.status_code}")  # never echo the body: it can contain the key
    try:
        content = r.json()["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise Unavailable("model returned an unexpected response shape") from None
    if not isinstance(content, str):
        raise Unavailable("model did not return text")
    return content


# --------------------------------------------------------------------------- patient profile and score

def profile_for(patient: str) -> dict:
    """Use the latest active ledger values for personal relevance."""
    from .. import ledger
    latest = {}
    facts = ledger.facts(patient, until=clock.real.iso())
    for fact in facts:
        latest.setdefault(fact["point"], fact["value"])
    drug_text = " ".join(str(f["value"]) for f in facts if f["point"] in ("point_2", "point_3", "point_4")).lower()
    drugs = [d for d in TERMS["drugs"] if _hits(drug_text, d["terms"] + d["portrait_values"])]
    if latest.get("point_160") == "否":
        drugs = []
    return {"patient": patient, "disease": "前列腺癌", "drugs": [d["key"] for d in drugs],
            "classes": sorted({d["class"] for d in drugs}), "phase": latest.get("point_53"),
            "stage": latest.get("point_147"), "age": latest.get("x_age"),
            "surgery": "point_182" in latest,
            "continence": any(key in latest for key in ("x_pads", "point_637", "point_639", "point_643")),
            "comorbid": [c for c in TERMS["comorbid"] if c in str(latest.get("point_141", ""))]}


def profile_hash(prof: dict, interests: list[str]) -> str:
    core = {k: prof.get(k) for k in ("drugs", "classes", "stage", "phase", "continence", "comorbid")}
    core["interests"] = sorted(interests)
    return hashlib.sha1(json.dumps(core, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:10]


_interest_cache: dict[str, tuple[float, list[str]]] = {}


def _cached_interests(patient: str) -> list[str] | None:
    hit = _interest_cache.get(patient)
    if hit and time.time() - hit[0] < 600:
        return hit[1]


async def interests_of(patient: str) -> list[str]:
    """Topics of interest from memory (关心的话题); tolerant of an unavailable capsule."""
    cached = _cached_interests(patient)
    if cached is not None:
        return cached
    topics: list[str] = []
    try:
        from . import get_memory
        async with asyncio.timeout(INTEREST_TIMEOUT):
            lines = await get_memory().recall(patient, "关心的话题 想了解", 8)
        blob = " ".join(str(l.get("text", "")) for l in lines).lower()
        for name, words in TERMS["interest_topics"].items():
            if any(w.lower() in blob for w in words):
                topics.append(name)
    except Exception as e:  # Unavailable or anything else: memory is optional here
        log.info("interests unavailable: %s", type(e).__name__)
    _interest_cache[patient] = (time.time(), topics)
    return topics


def _hay(item: dict) -> str:
    return " ".join([item.get("title") or "", item.get("summary") or "", " ".join(item.get("topics") or []),
                     " ".join(item.get("tags") or []), item.get("title_raw") or "", item.get("abstract") or ""]).lower()


def _hits(hay: str, terms) -> list[str]:
    return [term for term in terms if (
        re.search(rf"(?<![a-z0-9]){re.escape(term.lower())}(?![a-z0-9])", hay)
        if term.isascii() and term.isalnum() and len(term) <= 3 else term.lower() in hay
    )]


def topic_of(item: dict) -> str:
    hay = _hay(item)
    best, best_n = "general", 0
    for name, terms in TERMS["topics"].items():
        n = len(_hits(hay, terms))
        if n > best_n:
            best, best_n = name, n
    return best


_RESISTANT = re.compile(r"去势抵抗|\b(?:m|nm)?crpc\b|castration[- ]resistan", re.I)
_METASTATIC = re.compile(r"(?<!非)转移性|骨转移|远处转移|\bm(?:hspc|cspc|crpc)\b|"
                         r"\bmetastatic\b|\bmetastases\b", re.I)
_NONMETASTATIC = re.compile(r"非转移性|无远处转移|\bnon[- ]?metastatic\b", re.I)
_RECOVERY = re.compile(r"控尿|尿失禁|漏尿|盆底|尿垫|continence|pelvic floor|pad use", re.I)
_FOLLOWUP = re.compile(r"术[后後]|根治术|复查|生化复发|PSA|prostatectomy|post[- ]?operative|"
                       r"follow[- ]?up|biochemical recurrence|salvage|adjuvant", re.I)
_HORMONES = re.compile(r"内分泌|雄激素|激素治疗|睾酮|androgen|hormone|\bADT\b|GnRH", re.I)


def patient_topic_matches(text, profile):
    """Gate suggestions by the current clinical course and the item's study population."""
    clinical_state = " ".join(str(profile.get(key) or "") for key in ("phase", "stage"))
    metastatic = bool(_METASTATIC.search(_NONMETASTATIC.sub("", clinical_state))
                      or re.search(r"\bM1[abc]?\b|\bIVB\b", clinical_state, re.I))
    if _RESISTANT.search(text) and not _RESISTANT.search(clinical_state):
        return False
    if not metastatic and _METASTATIC.search(_NONMETASTATIC.sub("", text)):
        return False
    if profile.get("surgery") and _FOLLOWUP.search(text):
        return True
    if profile.get("continence") and _RECOVERY.search(text):
        return True
    if profile.get("drugs") and (_HORMONES.search(text) or any(
            _hits(text, drug["terms"]) for drug in TERMS["drugs"] if drug["key"] in profile["drugs"])):
        return True
    # score_item already demands personal relevance; here only exclusions apply.
    return True


def title_key(title):
    return re.sub(r"[\W_]+", "", title.casefold())


# Statistics stay out of what the patient reads (FX6C, DV U11: "p=0.212、B=0.075" in a summary): ratio and interval
# abbreviations, any test statistic written as a symbol and a value (p, B, β, r, t, F, z, n, χ²…), "p 值", "±",
# and the wording of significance testing.
_STAT = re.compile(r"\b(?:a?HR|a?OR|a?RR|CI)\s*(?=[=:： <>≤≥]*\d)|"
                   r"\b(?:HR|CI|OR|AUC|SMD|IQR)\b|置信区间|风险比|优势比|比值比|"
                   r"(?<![A-Za-z])(?:p|b|β|r|R2|R²|t|F|z|n|df|χ2|χ²|χ)\s*[=<>≤≥＝＜＞]\s*[-−–]?\s*\.?\d|"
                   r"(?<![A-Za-z])p\s*值|统计学|显著性|标准差|±", re.I)


def patient_news_sentences(text):
    from ..medical.patient_copy import plain_text

    text = plain_text(text)
    text = re.sub(r"[（(]([^()（）]*)[）)]",
                  lambda match: "" if _STAT.search(match[1]) else match[0], text)
    clean = []
    for sentence in re.split(r"(?<=[。！？!?])|(?<=\.)\s+", " ".join(text.split())):
        if not _STAT.search(sentence) and _has_news_content(sentence):
            clean.append(sentence)
    return clean[:3]


def score_item(item: dict, prof: dict, interests: list[str]) -> dict:
    """Deterministic relevance. Returns {score, reasons[], topic, relevant: bool}."""
    hay = _hay(item)
    s = 0.0
    reasons: list[str] = []
    disease = _hits(hay, TERMS["disease"])
    if disease:
        s += W["disease"]
        reasons.append("讲的是前列腺癌")
    drug_s = 0.0
    for d in TERMS["drugs"]:
        if d["key"] in prof.get("drugs", []) and _hits(hay, d["terms"]):
            drug_s += W["drug"]
            reasons.append(f"提到你在用的药（{d['terms'][0]}）")
    s += min(drug_s, W["drug_cap"])
    class_s = 0.0
    for cls, terms in TERMS["classes"].items():
        mine = cls == "adt" and prof.get("drugs") or cls in prof.get("classes", [])
        if mine and _hits(hay, terms):
            class_s += W["class"]
            reasons.append({"adt": "跟内分泌治疗（降雄激素）有关", "ar_inhibitor": "跟你用的这类抗雄激素药有关",
                            "gnrh_agonist": "跟你打的这类针有关"}[cls])
    s += min(class_s, W["class_cap"])
    cont = bool(prof.get("continence")) and bool(_hits(hay, TERMS["continence"]))
    if cont:
        s += W["continence"]
        reasons.append("说的是术后漏尿和盆底训练")
    if disease and prof.get("surgery") and _FOLLOWUP.search(item.get("title") or ""):
        s += 2
        reasons.append("说的是术后复查和恢复")
    if disease and prof.get("phase") and _hits(hay, TERMS["phase"].get(prof["phase"], [])):
        s += W["phase"]
        reasons.append(f"跟你现在的{prof['phase']}阶段有关")
    if disease and prof.get("stage") and _hits(hay, TERMS["stage"].get(prof["stage"], [])):
        s += W["stage"]
        reasons.append("跟你的分期有关")
    for c in prof.get("comorbid", []):
        if (disease or drug_s) and _hits(hay, TERMS["comorbid"].get(c, [])):
            s += W["comorbid"]
            reasons.append(f"提到{c}")
    for t in interests:
        if _hits(hay, TERMS["interest_topics"].get(t, [])):
            s += W["interest"]
            reasons.append(f"你关心{t}")
            break
    if not disease and _hits(hay, TERMS["other_cancers"]):
        s += W["other_cancer_penalty"]
    if _hits(hay, TERMS["advanced"]):
        s += W["advanced_penalty"]
    if not (disease or drug_s or cont):
        s = min(s, 1.0)
    s = max(s, 0.0)
    return {"score": s, "reasons": reasons, "topic": topic_of(item), "relevant": s >= W["threshold"]}


# --------------------------------------------------------------------------- storage

def upsert_items(items: list[dict]) -> list[dict]:
    """Store raw items; returns those that were new."""
    conn = db.connect()
    new = []
    for it in items:
        row = conn.execute("SELECT item_id FROM frontier_items WHERE item_id=?", (it["item_id"],)).fetchone()
        if row:
            continue
        conn.execute("INSERT INTO frontier_items(item_id, raw_json, fetched_at) VALUES (?,?,?)",
                     (it["item_id"], json.dumps(it, ensure_ascii=False), clock.real.iso()))
        new.append(it)
    return new


def get_item(item_id: str) -> dict | None:
    row = db.connect().execute("SELECT raw_json FROM frontier_items WHERE item_id=?", (item_id,)).fetchone()
    return json.loads(row["raw_json"]) if row else None


def _in_window(items, now, days):
    cut = now - timedelta(days=days)
    return [item for item in items if (pub := _parse_dt(item.get("published_at"))) and cut <= pub <= now]


def stored_items(max_age_days: int = 8, *, now=None) -> list[dict]:
    rows = db.connect().execute("SELECT raw_json FROM frontier_items")
    return _in_window((json.loads(row["raw_json"]) for row in rows), now or clock.real.now(), max_age_days)


def _json_col(item_id: str, col: str) -> dict:
    row = db.connect().execute(f"SELECT {col} FROM frontier_items WHERE item_id=?", (item_id,)).fetchone()
    return json.loads(row[0]) if row and row[0] else {}


def _save_col(item_id: str, col: str, value: dict) -> None:
    db.connect().execute(f"UPDATE frontier_items SET {col}=? WHERE item_id=?", (json.dumps(value, ensure_ascii=False), item_id))


# --------------------------------------------------------------------------- LLM check and rewrite

def _json_obj(text: str):
    m = re.search(r"\{.*\}|\[.*\]", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except ValueError:
        return None


def _drug_name(key: str) -> str:
    return next((d['terms'][0] for d in TERMS['drugs'] if d['key'] == key), key)


def similar_drug(item: dict, prof: dict) -> bool:
    """True when the item names a drug of one of his drug classes that he is not on, and none of his own drugs."""
    hay = _hay(item)
    mine = set(prof.get("drugs") or [])
    classes = set(prof.get("classes") or [])
    named = {d["key"]: d for d in TERMS["drugs"] if _hits(hay, d["terms"])}
    if not named or mine & set(named):
        return False
    return any(d["class"] in classes for d in named.values())


CHECK_SYSTEM = (
    "你是医学资讯筛选员，要替这一位患者把关。只回答一个问题：这条资讯对这位患者本人有没有用？"
    "判断只看他的病种、他现在正在用的具体药物、他所处的阶段（前列腺癌根治术后辅助治疗期、控尿恢复）。"
    "同一类别但不是他正在用的药，只有当资讯的结论确实可能影响他这一类治疗时才算有关；"
    "只是别的药、别的病种、别的癌分期、或一般性科普，一律回答 false。拿不准就回答 false。"
    "只输出一行 JSON，不要任何其他文字，不要思考过程："
    "{\"yes\": true或false, \"similar\": 资讯讲的是同类别但不是他正在用的药则为true否则false, "
    "\"why\": \"不超过 30 字的中文理由，用你来称呼读者，说明和读者本人的关系\"}。")


def _relevance_key(prof, interests):
    return f"{prof['patient']}:{profile_hash(prof, interests)}"


def _with_similarity(verdict, item, prof):
    return {**verdict, "similar": bool(verdict.get("similar")) or similar_drug(item, prof)}


async def llm_check(item: dict, prof: dict, interests: list[str]) -> dict:
    """yes/no + similar-drug flag + why, cached per item + patient profile hash."""
    key = _relevance_key(prof, interests)
    cache = _json_col(item["item_id"], "relevance_json")
    if key in cache:
        return _with_similarity(cache[key], item, prof)
    desc = (f"病种：{prof['disease']}；年龄：{prof.get('age') or '未知'}；阶段：{prof.get('phase') or '未知'}；"
            f"分期：{prof.get('stage') or '未知'}；他正在用的药：{'、'.join(_drug_name(k) for k in prof['drugs']) or '未知'}；"
            f"药物类别：{'、'.join(prof.get('classes') or []) or '未知'}；"
            f"合并症记录：{'、'.join(prof['comorbid']) or '未提供'}。")
    msgs = [{"role": "system", "content": CHECK_SYSTEM},
            {"role": "user", "content": f"{desc}\n资讯标题：{item['title']}\n导读：{item.get('summary') or ''}"}]
    out = await llm_chat(msgs, 600)
    m = re.search(r'"yes"\s*:\s*"?(true|false)', out, re.I)
    if not m:
        return {"yes": False, "similar": False, "why": "模型没有给出明确判断"}  # not cached: asked again next time
    why = re.search(r'"why"\s*:\s*"([^"]*)', out)
    sim = re.search(r'"similar"\s*:\s*"?(true|false)', out, re.I)
    verdict = {"yes": m.group(1).lower() == "true", "similar": bool(sim and sim.group(1).lower() == "true"),
               "why": (why.group(1) if why else "")[:80]}
    cache = _json_col(item["item_id"], "relevance_json")
    _save_col(item["item_id"], "relevance_json", {**cache, key: verdict})
    return _with_similarity(verdict, item, prof)


last_reject = ""
_SENT_SPLIT = re.compile(r"(?<=[。！？!?])")


from ..medical.patient_copy import catchphrase  # noqa: E402


def _plain_sentences(sentences):
    from ..medical.patient_copy import plain_text

    return [plain_text(sentence).replace("类似的药", "同类的药") for sentence in sentences]


# The reader is never placed in the study population ("像你这样的术后患者", "让你这类先天失音乐者"): a study is about
# its own participants; how it may relate to him is said separately (the card's reason, or the similar-drug sentence).
_READER_IN_STUDY = re.compile(r"像[你您](?:这样|这种|一样|们)|[你您](?:这类|这种|这样的|们这)|[和跟与同][你您](?:一样|相似|类似|相同|差不多)|"
                              r"[你您]这一?类|包括[你您]|[你您]也(?:在|是)(?:其中|研究)")


def reader_in_study(sentence: str) -> bool:
    return bool(_READER_IN_STUDY.search(sentence))


def validate_rewrite(text: str, similar: bool = False) -> tuple[list[str] | None, str]:
    """Return (three sentences, "") or (None, reason)."""
    text = text.strip()
    obj = _json_obj(text) if text[:1] in "[{" or "```" in text else None
    if isinstance(obj, dict):
        obj = obj.get("sentences") or obj.get("text")
    if isinstance(obj, list):
        sents = [str(s).strip() for s in obj]
    else:
        body = obj if isinstance(obj, str) else text
        body = re.sub(r"(?m)^\s*(\d+[.、)]|[-•*])\s*", "", body)
        body = re.sub(r"(?m)^\s*(来源|出处|改写如下|以下是改写)[:：].*$", "", body).replace("**", "")
        sents = [s.strip() for s in _SENT_SPLIT.split(body.replace("\n", "")) if s.strip()]
    if len(sents) != 3:
        return None, f"need exactly 3 sentences, got {len(sents)}"
    for s in sents:
        if not re.search(r"[一-鿿]", s):
            return None, "not Chinese"
        if len(s) > 30 or len(s) < 6:
            return None, "sentence length"
        if not re.search(r"[。！？]$", s):
            sents[sents.index(s)] = s + "。"
        if _STAT.search(s):
            return None, "statistical shorthand"
        if reader_in_study(s):
            return None, "reader placed in the study population"
        if "http" in s.lower():
            return None, "link inside a sentence"
        if phrase := catchphrase(s):
            return None, f"catchphrase {phrase}"
        if "！" in s or "!" in s:
            return None, "exclamation mark"
        for w in TERMS["banned_words"]:
            if w in s.lower():
                return None, f"banned word {w}"
        for p in TERMS["advice_patterns"]:
            if p in s:
                return None, f"advice wording {p}"
    sents = _plain_sentences(sents)
    if similar and not any("同类" in s and "不是你" in s for s in sents):
        return None, "must say it is about a similar drug, not his"
    return sents, ""


SIMILAR_RULE = ("这条研究讲的是和他在用的药同一类、但不是他在用的药。三句话里必须有一句明确写出“这说的是同类的药，不是你在用的那种”，"
                "不能让人以为这是他正在用的药。")


def _rewrite_variant(cached, similar):
    slot = cached.get("similar") if similar else cached
    if isinstance(slot, dict) and slot.get("sentences"):
        sentences = [part for sentence in _plain_sentences(slot["sentences"]) for part in patient_news_sentences(sentence)]
        if len(sentences) == 3 and not any(map(reader_in_study, sentences)) and not any(map(catchphrase, sentences)) and (
                not similar or any("同类" in s and "不是你" in s for s in sentences)):
            return {**slot, "sentences": sentences}


async def rewrite(item: dict, similar: bool = False) -> dict | None:
    """Three plain sentences, cached per item (and per variant); None when the model cannot produce a valid one."""
    cached = _json_col(item["item_id"], "rewrite_json")
    if hit := _rewrite_variant(cached, similar):
        return hit
    base = [{"role": "system", "content": "用平实清楚的中文写三句，每句不超过 30 字，不用“你听我说”“你猜怎么着”“你记着”“你放心”这类口头禅，不用感叹号。说做了什么、发现什么、结果有多确定。"
             "只讲研究本身：研究对象照原文说（比如“80 名做过手术的男性”），不要把读者说成研究里的人，不写“像你这样的”“你这类”“和你一样的”。"
             "不用“该研究”“表明”“显著”“患者”“受试者”和统计缩写。不要给治疗建议或写链接。"
             + (SIMILAR_RULE if similar else "") + "只输出这三句话。"},
            {"role": "user", "content": f"标题：{item['title']}\n导读：{item.get('summary') or ''}\n来源：{item.get('source') or ''}"}]
    reason = ""
    for attempt in range(2):
        msgs = list(base)
        if attempt:
            msgs.append({"role": "user", "content": f"上次不合格（{reason}）。请重写：正好三句，不含建议和禁用词，不把读者说成研究对象" + ("，其中一句要写明这说的是同类的药，不是你在用的那种。" if similar else "。")})
        sents, reason = validate_rewrite(await llm_chat(msgs, 2000), similar)
        if sents:
            rec = {"sentences": sents, "made_at": clock.real.iso()}
            cached = _json_col(item["item_id"], "rewrite_json")
            if similar:
                cached["similar"] = rec
                _save_col(item["item_id"], "rewrite_json", cached)
            else:
                _save_col(item["item_id"], "rewrite_json", {**cached, **rec})
            return rec
    log.info("rewrite rejected for %s: %s", item["item_id"], reason)
    global last_reject
    last_reject = reason
    return None


# --------------------------------------------------------------------------- structured facts (page visuals)

FACT_KINDS = ("结果已登记", "研究完成", "新发表", "指南更新", "招募中", "其他")
FACT_DESIGNS = ("随机对照", "回顾性", "前瞻性", "单臂", "荟萃分析", "综述", "指南", "其他")
FACTS_SYSTEM = (
    "你从一条医学资讯里抽取可画成图的事实，只用资讯原文里已有的数字，不要自己算、不要补。"
    "只输出一个对象：{\"kind\": 下列之一：" + "、".join(FACT_KINDS) + "，"
    "\"design\": 研究类型，下列之一：" + "、".join(FACT_DESIGNS) + "，原文没说就用\"其他\"，"
    "\"n\": 研究人数，原文写了的整数，没有就 null，"
    "\"figures\": 最多 3 项，每项 {\"label\": 不超过 12 字的指标名, \"unit\": \"%\"或\"\"或其他单位, "
    "\"values\": [{\"name\": 组名不超过 8 字, \"value\": 原文里的数字，照抄成字符串}] 最多 2 个}}。"
    "没有可比较的数字，figures 就给空数组。")


def _number_in(value, text: str) -> bool:
    return bool(re.search(r"(?<![\d.])" + re.escape(value) + r"(?![\d]|\.\d)", text))


def validate_facts(raw, source_text: str) -> dict:
    """Keep only what the model said that the source text proves: a figure survives when every number is in the text."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    if raw.get("kind") in FACT_KINDS and raw["kind"] != "其他":
        out["kind"] = raw["kind"]
    if raw.get("design") in FACT_DESIGNS and raw["design"] != "其他":
        out["design"] = raw["design"]
    n = raw.get("n")
    if isinstance(n, (int, float)) and not isinstance(n, bool) and n == int(n) and n > 0 and _number_in(str(int(n)), source_text):
        out["n"] = int(n)
    figures = []
    for fig in raw.get("figures") or []:
        if not isinstance(fig, dict) or not isinstance(fig.get("label"), str):
            continue
        values = []
        for entry in fig.get("values") or []:
            value = str(entry.get("value", "")).strip().removesuffix("%") if isinstance(entry, dict) else ""
            if re.fullmatch(r"\d+(?:\.\d+)?", value) and _number_in(value, source_text):
                values.append({"name": str(entry.get("name") or "")[:8], "value": float(value), "text": value})
        if values and len(values) == len(fig.get("values") or []):
            figures.append({"label": fig["label"].strip()[:12], "unit": str(fig.get("unit") or "")[:6], "values": values[:2]})
    if figures[:3]:
        out["figures"] = figures[:3]
    return out


def _facts_source(item: dict) -> str:
    return "\n".join(str(item.get(key) or "") for key in ("title", "summary", "abstract"))


async def ensure_facts(item: dict) -> dict:
    """Facts for an item, asked of the model once and cached in the item's own row; {} when it has none."""
    cached = _json_col(item["item_id"], "rewrite_json")
    if isinstance(cached.get("facts"), dict):
        return cached["facts"]
    source = _facts_source(item)
    out = await llm_chat([{"role": "system", "content": FACTS_SYSTEM},
                          {"role": "user", "content": source[:3000]}], 600)
    facts = validate_facts(_json_obj(out), source)
    _save_col(item["item_id"], "rewrite_json", {**_json_col(item["item_id"], "rewrite_json"), "facts": facts})
    return facts


def cached_facts(item_id: str) -> dict:
    facts = _json_col(item_id, "rewrite_json").get("facts")
    return facts if isinstance(facts, dict) else {}


def ranked_for_page(patient: str, count: int = 8) -> list[dict]:
    return [item for entry in foryou_view(patient)[:count] if (item := get_item(entry["item_id"]))]


async def backfill_facts(patient: str, limit: int = 4) -> int:
    """Give the items the page would show their facts; at most `limit` model calls a round."""
    done = 0
    try:
        for item in ranked_for_page(patient):
            if done >= limit:
                break
            if isinstance(_json_col(item["item_id"], "rewrite_json").get("facts"), dict):
                continue
            await ensure_facts(item)
            done += 1
    except Unavailable as e:
        log.info("facts deferred, model unavailable: %s", e)
    return done


# --------------------------------------------------------------------------- pacing and pushes

_busy: set[str] = set()


def set_busy(patient: str, busy: bool) -> None:
    """S1 calls this while a task (booking, recognition, long answer) is running for the patient."""
    (_busy.add if busy else _busy.discard)(patient)


def is_busy(patient: str) -> bool:
    return patient in _busy


def in_quiet_hours(now: datetime | None = None) -> bool:
    n = now or clock.real.now()
    hm = (n.hour, n.minute)
    return hm >= QUIET_START or hm < QUIET_END


def daily_cap(patient: str, now: datetime | None = None) -> int:
    n = now or clock.real.now()
    since = (n - timedelta(days=LESS_DAYS)).isoformat(timespec="seconds")
    row = db.connect().execute(
        "SELECT 1 FROM frontier_prefs WHERE patient=? AND kind='less' AND created_at BETWEEN ? AND ? LIMIT 1",
        (patient, since, clock.real.iso(n)),
    ).fetchone()
    return DAILY_CAP // 2 if row else DAILY_CAP


def blocked_topics(patient: str) -> set[str]:
    return {r[0] for r in db.connect().execute("SELECT topic FROM frontier_prefs WHERE patient=? AND kind='not_this_kind' AND topic IS NOT NULL", (patient,))}


def pushes_on(patient: str, day: date) -> list[dict]:
    rows = db.connect().execute(
        "SELECT p.item_id, p.pushed_at, p.feedback, m.card_id, m.topic, m.score, m.why, m.sentences_json FROM frontier_pushes p "
        "LEFT JOIN frontier_push_meta m ON m.patient=p.patient AND m.item_id=p.item_id WHERE p.patient=? ORDER BY p.pushed_at", (patient,)).fetchall()
    return [dict(r) for r in rows if (r["pushed_at"] or "")[:10] == day.isoformat()]


def _make_card(patient: str, title: str, data: dict) -> str:
    from ..appapi import cards
    return cards.create(patient, "push.news", title, data)


def _post_message(patient: str, speak: str, prompt_hint: str, card: str, conn) -> int:
    from ..appapi import inbox
    return inbox.post(patient, "news", speak, prompt_hint, card=card, conn=conn)


def _can_push_today(patient, now):
    return len(pushes_on(patient, now.date())) < daily_cap(patient, now)


async def push_cycle(patient: str, now: datetime | None = None) -> list[dict]:
    """Try to push at most one item. Returns the pushes made (0 or 1)."""
    n = now or clock.real.now()
    if is_busy(patient) or in_quiet_hours(n):
        return []
    if not _can_push_today(patient, n):
        return []
    prof = profile_for(patient)
    interests = await interests_of(patient)
    blocked = blocked_topics(patient)
    pushed_ids = {r[0] for r in db.connect().execute("SELECT item_id FROM frontier_pushes WHERE patient=?", (patient,))}
    cands = []
    for it in _patient_news(patient, stored_items(now=n)):
        if not patient_topic_matches(it["title"], prof):
            continue
        if pushed_ids.intersection([it["item_id"], *it.get("related_ids", [])]):
            continue
        sc = score_item(it, prof, interests)
        if sc["relevant"] and sc["topic"] not in blocked:
            cands.append((sc["score"], it["published_at"] or "", it, sc))
    cands.sort(key=lambda c: (c[0], c[1]), reverse=True)
    for _, _, it, sc in cands[: int(W["llm_candidates"])]:
        try:
            verdict = await llm_check(it, prof, interests)
            if not verdict["yes"]:
                continue
            rw = await rewrite(it, verdict.get("similar", False))
            if rw:
                try:
                    await ensure_facts(it)
                except Unavailable:
                    pass  # facts only draw the card; the push does not wait for them
        except Unavailable as e:
            log.info("push deferred, model unavailable: %s", e)
            return []
        if not rw:
            continue
        ready_at = now or clock.real.now()
        if is_busy(patient) or in_quiet_hours(ready_at):
            return []
        return _do_push(patient, it, sc, rw, ready_at)
    return []


def _do_push(patient: str, it: dict, sc: dict, rw: dict, n: datetime) -> list[dict]:
    pub = _parse_dt(it.get("published_at"))
    data = {"item_id": it["item_id"], "sentences": rw["sentences"],
            "source": {"name": it.get("source") or "", "url": it.get("url") or "", "date": pub.date().isoformat() if pub else None}}
    data.update(_card_facts(it))
    with db.tx() as conn:
        sent = conn.execute("SELECT 1 FROM frontier_pushes WHERE patient=? AND item_id=?", (patient, it["item_id"]))
        if sent.fetchone() or not _can_push_today(patient, n) or sc["topic"] in blocked_topics(patient):
            return []
        card = _make_card(patient, "一条新进展", data)
        lead = next((x for x in rw["sentences"] if "同类" in x and "不是你" in x), rw["sentences"][0])
        speak = "看到一条跟你有关的新进展：" + lead
        hint = ("这是一条已经改写好的公开研究进展，不是治疗建议。用两三句大白话告诉他，说明出处（" + (it.get("source") or "") +
                "），不要给用药或治疗建议；他问细节时可以用 news_search 再查。")
        _post_message(patient, speak, hint, card, conn)
        conn.execute("INSERT OR REPLACE INTO frontier_pushes(patient, item_id, pushed_at, feedback) VALUES (?,?,?,NULL)", (patient, it["item_id"], clock.real.iso(n)))
        conn.execute("INSERT OR REPLACE INTO frontier_push_meta(patient, item_id, card_id, topic, score, why, sentences_json) VALUES (?,?,?,?,?,?,?)",
                     (patient, it["item_id"], card, sc["topic"], sc["score"], "；".join(sc["reasons"]), json.dumps(rw["sentences"], ensure_ascii=False)))
    bus.publish({"kind": "xiaoyin.news_push", "source": "system", "actor": {"type": "frontier", "id": it["item_id"]},
                 "target": {"type": "patient", "id": patient}, "data": {"item_id": it["item_id"], "title": it["title"]},
                 "text": "小茵推送了一条前沿进展", "counts": []})
    return [{"patient": patient, "item_id": it["item_id"], "card": card}]


def _population_criteria(item: dict) -> dict | None:
    """Find the disease, treatment and postoperative cohorts described by an article."""
    hay = _hay(item)
    scope = TERMS["population_scope"]
    disease = any(term != "前列腺" for term in _hits(hay, TERMS["disease"]))
    if not disease and (_hits(hay, TERMS["other_cancers"]) or _hits(hay, scope["other_populations"])):
        return None

    drugs = [d for d in TERMS["drugs"] if _hits(hay, d["terms"])]
    explicit_adt = _hits(hay, scope["adt"])
    postoperative = _hits(hay, scope["postoperative"])
    postoperative_continence = postoperative and _hits(hay, TERMS["continence"])
    if not (disease or drugs or explicit_adt or postoperative_continence):
        return None

    criteria = {"condition": "prostate_cancer"}
    if drugs:
        criteria["regimen_any"] = sorted({name for drug in drugs for name in drug["portrait_values"] + drug["terms"]})
    else:
        classes = [name for name, terms in TERMS["classes"].items() if _hits(hay, terms)]
        if "adt" in classes:
            criteria["on_adt"] = True
        elif classes:
            criteria["regimen_any"] = [v for d in TERMS["drugs"] if d["class"] in classes for v in d["portrait_values"]]
    stages = [stage for stage, terms in TERMS["stage"].items() if _hits(hay, terms)]
    if stages:
        criteria["stage_in"] = stages
    elif _hits(hay, scope["metastatic"]):
        criteria["metastatic"] = True
    if postoperative:
        criteria["prior_prostatectomy"] = True
    return criteria


def population_relevance(item: dict) -> dict:
    from .. import population

    criteria = _population_criteria(item)
    return {"relevant": population.count_relevant(criteria) if criteria else 0, "basis": "population"}


def ranked_population_items(items: list[dict], limit: int) -> list[tuple[dict, int]]:
    """Rank relevant items, preserving the caller's recency order on equal scores."""
    ranked = sorted(items, key=lambda item: score_item(item, _POPULATION_PROFILE, [])["score"], reverse=True)
    matches = []
    for item in ranked:
        relevant = population_relevance(item)["relevant"]
        if relevant:
            matches.append((item, relevant))
            if len(matches) == limit:
                break
    return matches


def publish_event(item: dict, pushed: int) -> dict | None:
    rel = population_relevance(item)
    if rel["relevant"] <= 0:
        return None
    return bus.publish({"kind": "frontier.publish", "source": "system", "actor": {"type": "frontier", "id": item["item_id"]},
                        "data": {"item_id": item["item_id"], "title": item["title"], "relevant": rel["relevant"], "pushed": pushed,
                                 "relevant_basis": rel["basis"]},
                        "text": f"一条新的前沿进展可能与 {rel['relevant']} 位患者有关。",
                        "counts": []})


# --------------------------------------------------------------------------- poller

_last_poll: float | None = None


async def poll_once(force: bool = False) -> list[dict]:
    """Pull recent items, store them, push for live patients, emit frontier.publish per new item."""
    global _last_poll
    tick = time.monotonic()
    if not force and _last_poll is not None and tick - _last_poll < POLL_INTERVAL:
        return []
    _last_poll = tick
    now = clock.real.now()
    try:
        items = await adapter().recent(now - timedelta(days=FEED_DAYS), 300)
    except Unavailable as e:
        log.warning("frontier poll skipped: %s", e)
        items = []
    new = upsert_items(_in_window(items, clock.real.now(), FEED_DAYS))
    pushed_by_item: dict[str, int] = {}
    for p in LIVE_PATIENTS:
        try:
            for push in await push_cycle(p):
                pushed_by_item[push["item_id"]] = pushed_by_item.get(push["item_id"], 0) + 1
        except Exception:
            log.exception("push cycle failed")
    for it in new:
        publish_event(it, pushed_by_item.get(it["item_id"], 0))
    for p in LIVE_PATIENTS:
        try:
            await backfill_facts(p)
        except Exception:
            log.exception("facts backfill failed")
    return new


async def poll_loop() -> None:
    global _last_poll
    try:
        while True:
            try:
                await poll_once()
            except Exception:
                log.exception("frontier poller error")
            await asyncio.sleep(10)
    finally:
        _last_poll = None


# --------------------------------------------------------------------------- reads used by tools and pages

def _card_facts(it: dict) -> dict:
    facts = cached_facts(it["item_id"])
    return {key: facts[key] for key in ("kind", "design", "n", "figures") if key in facts}


def _card_item(it: dict, rw: dict, sc: dict | None = None) -> dict:
    pub = _parse_dt(it.get("published_at"))
    out = {"item_id": it["item_id"], "title": it["title"], "sentences": _plain_sentences(rw["sentences"]),
           "source": {"name": it.get("source") or "", "url": it.get("url") or "", "date": pub.date().isoformat() if pub else None}}
    if sc:
        out["why"] = "；".join(sc["reasons"])
    if related := it.get("related_ids"):
        out["also_count"] = len(related)
    out.update(_card_facts(it))
    return out


SEARCH_TOPICS = {
    "continence": [*TERMS["continence"], "尿控", "pfmt", "urinary leakage"],
    "medication": [*TERMS["interest_topics"]["用药"], *TERMS["topics"]["hormone_therapy"],
                   *(term for drug in TERMS["drugs"] for term in drug["terms"])],
    "hormone_therapy": [*TERMS["topics"]["hormone_therapy"], *TERMS["classes"]["ar_inhibitor"]],
    "exercise": [*TERMS["topics"]["recovery_exercise"], *TERMS["interest_topics"]["运动"]],
    "followup": [*TERMS["topics"]["imaging_followup"], *TERMS["interest_topics"]["复查"]],
    "safety": TERMS["topics"]["safety"],
    "nutrition": TERMS["interest_topics"]["饮食"],
    "sexual_function": TERMS["interest_topics"]["性功能"],
}
SEARCH_CONTEXT = (TERMS["disease"], TERMS["population_scope"]["postoperative"])


def _query_topics(query: str):
    query = query.casefold()
    groups = {key: words for key, words in SEARCH_TOPICS.items() if _hits(query, words)}
    named_drugs = [drug["terms"] for drug in TERMS["drugs"] if _hits(query, drug["terms"])]
    if named_drugs:
        # Exact drug names take precedence over the class they imply.
        groups.pop("hormone_therapy", None)
    if named_drugs or "hormone_therapy" in groups or "safety" in groups:
        groups.pop("medication", None)
    if "continence" in groups:
        groups.pop("exercise", None)
    if groups or named_drugs:
        return [*groups.values(), *named_drugs]
    if _hits(query, TERMS["topics"]["surgery"]) and not _hits(query, TERMS["population_scope"]["postoperative"]):
        return [TERMS["topics"]["surgery"]]
    # Keep unrecognized phrases literal. Known context alone is useful for a broad query.
    context = [words for words in SEARCH_CONTEXT if _hits(query, words)]
    residual = query
    for term in sorted((term for words in context for term in words), key=len, reverse=True):
        residual = residual.replace(term, " ")
    if context and not re.sub(r"[\W_]+", "", residual):
        return context
    return [(query,)]


async def _search_rewrite(item, prof, interests, key):
    """Overlap the profile check with the query-independent rewrite."""
    planned_similar = similar_drug(item, prof)
    cached = _json_col(item["item_id"], "relevance_json").get(key)
    if cached is not None:
        verdict = _with_similarity(cached, item, prof)
        return await rewrite(item, verdict["similar"]) if verdict["yes"] else None

    async def draft():
        try:
            return await rewrite(item, planned_similar)
        except Unavailable as exc:
            return exc

    async with asyncio.TaskGroup() as tasks:
        draft_task = tasks.create_task(draft())
        try:
            verdict = await llm_check(item, prof, interests)
        except Unavailable as exc:
            verdict = None
            check_error = exc
        if not verdict or not verdict["yes"] or verdict["similar"] != planned_similar:
            draft_task.cancel()
    if verdict is None:
        raise check_error
    if not verdict["yes"]:
        return None
    if verdict["similar"] != planned_similar:
        return await rewrite(item, verdict["similar"])
    result = draft_task.result()
    if isinstance(result, Unavailable):
        raise result
    return result


async def search_for(patient: str, query: str | None, limit: int = 3) -> tuple[list[dict], bool]:
    """Return ranked items and whether the search deadline omitted work."""
    deadline = asyncio.get_running_loop().time() + SEARCH_TIMEOUT
    prof = profile_for(patient)
    interests = _cached_interests(patient) or []
    key = _relevance_key(prof, interests)
    literal = query.casefold() if query else ""
    groups = _query_topics(literal) if literal else []
    context = [words for words in SEARCH_CONTEXT if _hits(literal, words)]
    days = FEED_DAYS if query else 8
    matches = {}
    seen = set()
    unavailable = False
    timed_out = False

    def ranked(items):
        candidates = []
        for item in _patient_news(patient, items):
            if item["item_id"] in seen:
                continue
            hay = _hay(item)
            hits = [_hits(hay, words) for words in groups]
            if not all(hits):
                continue
            score = score_item(item, prof, interests)
            if query or score["relevant"]:
                title = (item.get("title") or "").casefold()
                rank = (bool(literal and literal in hay),
                        sum(bool(_hits(title, words)) for words in groups),
                        sum(bool(_hits(hay, words)) for words in context),
                        sum(len(words) for words in hits), score["score"])
                candidates.append((rank, item, score))
        return sorted(candidates, key=lambda candidate: candidate[0], reverse=True)

    def pick_cached(candidates):
        pending = []
        for rank, item, score in candidates:
            item_id = item["item_id"]
            verdict = _json_col(item_id, "relevance_json").get(key)
            if verdict is None:
                pending.append((rank, item, score))
                continue
            if not verdict["yes"]:
                seen.add(item_id)
                continue
            similar = _with_similarity(verdict, item, prof)["similar"]
            if rw := _rewrite_variant(_json_col(item_id, "rewrite_json"), similar):
                matches[item_id] = (rank, item, rw, score)
                seen.add(item_id)
                if len(matches) >= limit:
                    break
            else:
                pending.append((rank, item, score))
        return pending

    async def resolve(rank, item, score):
        nonlocal unavailable
        seen.add(item["item_id"])
        try:
            if rw := await _search_rewrite(item, prof, interests, key):
                matches[item["item_id"]] = (rank, item, rw, score)
        except Unavailable:
            unavailable = True

    async def complete(candidates):
        candidates = pick_cached(candidates)[:max(limit * 2, SEARCH_CONCURRENCY)]
        for offset in range(0, len(candidates), SEARCH_CONCURRENCY):
            if len(matches) >= limit:
                break
            async with asyncio.TaskGroup() as tasks:
                for rank, item, score in candidates[offset:offset + SEARCH_CONCURRENCY]:
                    tasks.create_task(resolve(rank, item, score))

    try:
        async with asyncio.timeout_at(deadline):
            await complete(ranked(stored_items(days)))
            if len(matches) < limit:
                if query:
                    found = await adapter().search(query, 30)
                else:
                    found = await adapter().recent(clock.real.now() - timedelta(days=days), 30)
                found = _in_window(found, clock.real.now(), days)
                upsert_items(found)
                await complete(ranked(found))
    except TimeoutError:
        timed_out = True
    except Unavailable:
        unavailable = True
    if unavailable and not (matches or timed_out):
        raise Unavailable("frontier search or rewrite unavailable")
    grouped = _patient_news(patient, (item for _, item, _, _ in matches.values()))
    grouped.sort(key=lambda item: matches[item["item_id"]][0], reverse=True)
    return [_card_item(item, *matches[item["item_id"]][2:]) for item in grouped[:limit]], timed_out


def todays_pushes(patient: str) -> list[dict]:
    out = []
    for r in pushes_on(patient, clock.real.today()):
        it = get_item(r["item_id"])
        if not it or not r["sentences_json"]:
            continue
        d = _card_item(it, {"sentences": json.loads(r["sentences_json"])})
        d.update({"card": r["card_id"], "pushed_at": r["pushed_at"], "feedback": r["feedback"]})
        out.append(d)
    return out


def foryou_view(patient: str) -> list[dict]:
    """Rank dated, personally relevant articles without making model calls for the page."""
    profile = profile_for(patient)
    interests = _cached_interests(patient) or []
    relevance_key = _relevance_key(profile, interests)
    rows = db.connect().execute(
        """SELECT p.item_id, p.feedback, m.sentences_json
           FROM frontier_pushes p LEFT JOIN frontier_push_meta m USING(patient, item_id)
           WHERE p.patient=?""",
        (patient,),
    )
    pushes = {row["item_id"]: row for row in rows}
    eligible = []
    blocked = blocked_topics(patient)
    for item in stored_items(FEED_DAYS):
        item_id = item["item_id"]
        score = score_item(item, profile, interests)
        if not score["relevant"] or score["topic"] in blocked or not patient_topic_matches(item["title"], profile):
            continue
        verdict = _json_col(item_id, "relevance_json").get(relevance_key)
        if verdict and not verdict["yes"]:
            continue
        push = pushes.get(item_id)
        similar = similar_drug(item, profile)
        rewrite_data = _rewrite_variant(_json_col(item_id, "rewrite_json"), similar)
        if push and push["sentences_json"]:
            sentences = [part for sentence in json.loads(push["sentences_json"]) for part in patient_news_sentences(sentence)]
        elif rewrite_data:
            sentences = rewrite_data["sentences"]
        elif not similar:
            sentences = patient_news_sentences(item.get("summary") or item.get("abstract") or "")
        else:
            continue
        if not sentences:
            continue
        eligible.append({**item, "one_line": sentences[0], "sentences": sentences, "relevance": score["score"]})
    out, titles = [], set()
    for item in _patient_news(patient, eligible):
        key = title_key(item["title"])
        if key in titles:
            continue
        titles.add(key)
        item_id = item["item_id"]
        push = pushes.get(item_id)
        date = _parse_dt(item["published_at"]).date().isoformat()
        entry = {"item_id": item_id, "title": item["title"], "one_line": item["one_line"],
                 "sentences": item["sentences"], "source": item.get("source") or "", "date": date,
                 "url": item.get("url") or "", "relevance": item["relevance"], "pushed": push is not None}
        if related := item.get("related_ids"):
            entry["also_count"] = len(related)
        facts = cached_facts(item_id)
        entry.update({key: facts[key] for key in ("kind", "design", "n", "figures") if key in facts})
        verdict = _json_col(item_id, "relevance_json").get(relevance_key)
        if verdict and verdict.get("yes") and verdict.get("why"):
            entry["why"] = verdict["why"]
        if item.get("summary"):
            entry["summary"] = item["summary"]
        if push and push["feedback"]:
            entry["feedback"] = push["feedback"]
        out.append(entry)
    return sorted(out, key=lambda item: (item["relevance"], item["date"], item["item_id"]), reverse=True)


def record_feedback(patient: str, feedback: str, item_id: str | None) -> dict:
    with db.tx() as conn:
        if not item_id:
            row = conn.execute("SELECT item_id FROM frontier_pushes WHERE patient=? ORDER BY pushed_at DESC LIMIT 1", (patient,)).fetchone()
            item_id = row[0] if row else None
        elif not conn.execute("SELECT 1 FROM frontier_pushes WHERE patient=? AND item_id=?", (patient, item_id)).fetchone():
            raise KeyError(item_id)
        topic = None
        if item_id:
            m = conn.execute("SELECT topic FROM frontier_push_meta WHERE patient=? AND item_id=?", (patient, item_id)).fetchone()
            topic = m[0] if m else None
        if feedback == "not_this_kind" and not topic:
            return {"item_id": item_id, "topic": None, "daily_cap": daily_cap(patient)}
        if item_id:
            conn.execute("UPDATE frontier_pushes SET feedback=? WHERE patient=? AND item_id=?", (feedback, patient, item_id))
        if feedback in ("less", "not_this_kind"):
            pref_topic = topic if feedback == "not_this_kind" else None
            dup = conn.execute("SELECT 1 FROM frontier_prefs WHERE patient=? AND kind=? AND topic IS ? AND created_at>=?",
                               (patient, feedback, pref_topic, clock.real.iso(clock.real.now() - timedelta(hours=1)))).fetchone()
            if not dup:
                conn.execute("INSERT INTO frontier_prefs(patient, kind, topic, item_id, created_at) VALUES (?,?,?,?,?)",
                             (patient, feedback, pref_topic, item_id, clock.real.iso()))
    return {"item_id": item_id, "topic": topic, "daily_cap": daily_cap(patient)}
