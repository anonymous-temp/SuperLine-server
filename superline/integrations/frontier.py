"""C2 · Frontier feed: platform adapter, fake adapter, poller, relevance, rewrite, push pacing.

See docs/contracts/07-integrations.md (C2) and platform-routes.md. Everything that talks to the
network is injectable (httpx transports) so tests run offline.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx

from .. import bus, clock, db, ids
from ..config import CONFIG, ROOT
from .base import Unavailable

log = logging.getLogger("superline.frontier")

TERMS = json.loads(Path(__file__).with_name("frontier_terms.json").read_text(encoding="utf-8"))
W = TERMS["weights"]
DISCLAIMER = "这不是治疗建议"
DEEPSEEK_URL = "https://api.deepseek.com/v1/chat/completions"
LIVE_PATIENTS = ["P000043"]
DAILY_CAP = 2
QUIET_START = (22, 0)
QUIET_END = (7, 30)
MIN_PUSH_GAP_H = 3
LESS_DAYS = 14
POLL_SIM_MIN = 30
POLL_WALL_MIN = 5

_EXTRA_SCHEMA = """
CREATE TABLE IF NOT EXISTS frontier_push_meta (
  patient TEXT NOT NULL, item_id TEXT NOT NULL, card_id TEXT, topic TEXT, score REAL, why TEXT,
  sentences_json TEXT, PRIMARY KEY (patient, item_id));
CREATE TABLE IF NOT EXISTS frontier_prefs (
  id INTEGER PRIMARY KEY, patient TEXT NOT NULL, kind TEXT NOT NULL, topic TEXT, item_id TEXT, created_at TEXT NOT NULL);
"""


_schema_done: set[int] = set()


def _conn():
    conn = db.connect()
    if id(conn) not in _schema_done:
        conn.executescript(_EXTRA_SCHEMA)
        _schema_done.add(id(conn))
    return conn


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
    src = raw.get("source")
    src_name = src.get("name") if isinstance(src, dict) else (src or "")
    topics = [t.get("name") or t.get("slug") for t in raw.get("tags") or [] if isinstance(t, dict)]
    topics += [t.get("label") or t.get("key") for t in raw.get("specialties") or [] if isinstance(t, dict)]
    pub = _parse_dt(raw.get("publishedAt") or raw.get("timelineAt"))
    return {
        "item_id": "fr:" + str(raw["id"]),
        "title": raw.get("titleZh") or raw.get("title") or raw.get("titleRaw") or "",
        "summary": raw.get("summary") or "",
        "url": raw.get("url") or "",
        "source": src_name or raw.get("sourceType") or "",
        "published_at": clock.iso(pub) if pub else None,
        "topics": [t for t in topics if t],
        "tags": [t.get("slug") for t in raw.get("tags") or [] if isinstance(t, dict) and t.get("slug")],
        "language": raw.get("lang") or "zh",
        "evidence_type": raw.get("evidenceType"),
        "title_raw": raw.get("titleRaw"),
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
        try:
            return r.json()["data"]
        except (ValueError, KeyError) as e:
            raise Unavailable("platform answered garbage") from e

    async def _items(self, extra: dict, limit: int, window: str = "7d") -> list[dict]:
        params = {"view": "all", "window": window, "limit": min(limit, 50), **extra}
        data = await self._get("/api/frontier/items", params)
        return data.get("items") or []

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
        out = _dedupe([normalize_item(r) for r in raws])
        if since:
            out = [i for i in out if not i["published_at"] or _parse_dt(i["published_at"]) >= since]
        return out[:limit]

    async def search(self, query: str, limit: int = 10) -> list[dict]:
        raws = await self._items({"q": query, "sort": "relevance"}, limit, window="30d")
        return _dedupe([normalize_item(r) for r in raws])[:limit]

    async def detail(self, item_id: str) -> dict:
        data = await self._get("/api/frontier/items/" + item_id.removeprefix("fr:"))
        it = data.get("item") or {}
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


# Fixture items: clearly fictional sources under example.org. (id, hours_ago, title, summary, topics, source)
_FIXTURES = [
    ("a01", 5, "瑞维鲁胺用于高危前列腺癌根治术后辅助治疗的随访结果",
     "一项多中心研究随访了前列腺癌根治术后接受瑞维鲁胺辅助治疗的高危患者，报告了无进展生存和常见不良反应。", ["前列腺癌", "泌尿外科"], "示例泌尿学杂志"),
    ("a02", 9, "三个月缓释曲普瑞林与一个月制剂的睾酮抑制比较",
     "前列腺癌内分泌治疗中，每 84 天一次的双羟萘酸曲普瑞林与每月制剂在睾酮去势率上相近，注射次数更少。", ["前列腺癌", "GnRH"], "示例内分泌学报"),
    ("a03", 14, "盆底肌训练对前列腺癌根治术后尿失禁恢复的随机试验",
     "随机试验显示，术后早期开始盆底肌训练的患者，三个月时每日用垫量下降更明显。", ["尿失禁", "前列腺癌", "康复"], "示例康复医学杂志"),
    ("a04", 20, "雄激素剥夺治疗与心血管风险的系统评价",
     "系统评价汇总了前列腺癌雄激素剥夺治疗期间心血管事件的发生情况，合并高血压的患者需要更多随访。", ["前列腺癌", "心血管"], "示例循证泌尿学"),
    ("a05", 30, "新型雄激素受体抑制剂在非转移性前列腺癌中的疗效综述",
     "综述总结了雄激素受体抑制剂用于局部晚期、非转移性前列腺癌的证据和安全性。", ["前列腺癌", "AR 抑制剂"], "示例肿瘤学评论"),
    ("a06", 40, "前列腺癌根治术后早期控尿恢复的预测因素",
     "队列研究发现，术前膜部尿道长度和术后第一个月的盆底肌力与一年控尿恢复相关。", ["尿失禁", "前列腺癌"], "示例泌尿外科年鉴"),
    ("a07", 50, "前列腺特异性膜抗原 PET 在术后复发评估中的价值",
     "PSMA PET 在前列腺癌术后 PSA 升高患者中检出复发灶的比例高于传统影像。", ["前列腺癌", "影像"], "示例核医学杂志"),
    ("a08", 60, "转移性去势抵抗性前列腺癌的放射性配体治疗新数据",
     "一项研究报告了 177Lu 放射性配体在转移性去势抵抗性前列腺癌中的结果。", ["前列腺癌", "晚期"], "示例核医学杂志"),
    ("b01", 6, "CDK4/6 抑制剂用于乳腺癌辅助治疗的五年结果", "多中心试验报告了激素受体阳性乳腺癌患者的无病生存。", ["乳腺癌"], "示例肿瘤学评论"),
    ("b02", 12, "GLP-1 受体激动剂对 2 型糖尿病患者体重的影响", "荟萃分析显示 GLP-1 受体激动剂可降低体重和糖化血红蛋白。", ["糖尿病"], "示例内分泌学报"),
    ("b03", 18, "新冠加强针在老年人群中的保护效果", "观察性研究比较了不同接种间隔的保护效果。", ["感染"], "示例公共卫生"),
    ("b04", 24, "人工膝关节置换术后康复路径的比较", "快速康复路径缩短了住院天数。", ["骨科"], "示例骨科杂志"),
    ("b05", 36, "人工智能辅助肺结节良恶性判断的多中心验证", "模型在外部数据集上的曲线下面积为 0.91。", ["肺癌", "影像"], "示例影像学杂志"),
    ("b06", 48, "女性压力性尿失禁的吊带手术长期随访", "十年随访显示尿道中段吊带的主观治愈率保持稳定。", ["尿失禁", "女性"], "示例妇产学杂志"),
    ("b07", 70, "胃癌围手术期化疗方案的 III 期试验", "试验比较了两种围手术期化疗方案的总生存。", ["胃癌"], "示例肿瘤学评论"),
]


class FakeAdapter:
    """Deterministic in-memory adapter with ~15 fixture items; times are relative to the sim clock."""

    def _items(self) -> list[dict]:
        now = clock.now()
        out = []
        for fid, hours, title, summary, topics, source in _FIXTURES:
            out.append({
                "item_id": "fr:" + fid, "title": title, "summary": summary,
                "url": f"https://example.org/frontier/{fid}", "source": source,
                "published_at": clock.iso(now - timedelta(hours=hours)), "topics": topics,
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
        async with httpx.AsyncClient(transport=_llm_transport, timeout=60.0) as c:
            r = await c.post(DEEPSEEK_URL, json=body, headers={"Authorization": f"Bearer {key or 'test'}"})
    except httpx.HTTPError as e:
        raise Unavailable(f"model unreachable: {type(e).__name__}") from e
    if r.status_code != 200:
        raise Unavailable(f"model answered {r.status_code}")  # never echo the body: it can contain the key
    try:
        return r.json()["choices"][0]["message"]["content"] or ""
    except (ValueError, KeyError, IndexError) as e:
        raise Unavailable("model answered garbage") from e


# --------------------------------------------------------------------------- patient profile and score

def _short_id(patient: str) -> str:
    try:
        return "P%03d" % ids.patient_num(patient)
    except Exception:
        return patient


def profile_for(patient: str) -> dict:
    """Disease, drugs, stage, phase from the seed cohort (the live patient's ledger replaces it later)."""
    prof = {"patient": patient, "disease": "前列腺癌", "drugs": [], "classes": [], "stage": None, "phase": None,
            "continence": False, "comorbid": [], "interests": []}
    try:
        cohort = json.loads((ROOT / "data" / "seed" / "cohort.json").read_text(encoding="utf-8"))["patients"]
        rec = next((p for p in cohort if p["id"] == _short_id(patient)), None)
    except (OSError, ValueError, KeyError):
        rec = None
    if rec:
        vals: dict[str, list] = {}
        for f in rec.get("facts", []):
            vals.setdefault(f["point"], []).append(str(f["value"]))
        text = " ".join(vals.get("point_2", []) + vals.get("point_3", []) + vals.get("point_4", []))
        for d in TERMS["drugs"]:
            if any(t.lower() in text.lower() for t in d["terms"]) or any(v in vals.get("point_2", []) for v in d["portrait_values"]):
                prof["drugs"].append(d["key"])
                if d["class"] not in prof["classes"]:
                    prof["classes"].append(d["class"])
        prof["phase"] = (vals.get("point_53") or [None])[-1]
        prof["stage"] = (vals.get("point_147") or [None])[-1]
        prof["continence"] = bool(rec.get("groups", {}).get("continence_cohort"))
        prof["surgery"] = bool(rec.get("groups", {}).get("surgery"))
        prof["comorbid"] = [c for c in vals.get("point_141", []) if "高血压" in c] and ["高血压"] or []
    return prof


def profile_hash(prof: dict, interests: list[str]) -> str:
    core = {k: prof.get(k) for k in ("drugs", "classes", "stage", "phase", "continence", "comorbid")}
    core["interests"] = sorted(interests)
    return hashlib.sha1(json.dumps(core, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:10]


_interest_cache: dict[str, tuple[float, list[str]]] = {}


async def interests_of(patient: str) -> list[str]:
    """Topics of interest from memory (关心的话题); tolerant of an unavailable capsule."""
    hit = _interest_cache.get(patient)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    topics: list[str] = []
    try:
        from . import get_memory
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
    return [t for t in terms if t.lower() in hay]


def topic_of(item: dict) -> str:
    hay = _hay(item)
    best, best_n = "general", 0
    for name, terms in TERMS["topics"].items():
        n = len(_hits(hay, terms))
        if n > best_n:
            best, best_n = name, n
    return best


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
            reasons.append(f"提到他在用的药（{d['terms'][0]}）")
    s += min(drug_s, W["drug_cap"])
    class_s = 0.0
    for cls, terms in TERMS["classes"].items():
        mine = cls == "adt" and prof.get("drugs") or cls in prof.get("classes", [])
        if mine and _hits(hay, terms):
            class_s += W["class"]
            reasons.append({"adt": "涉及内分泌（雄激素剥夺）治疗", "ar_inhibitor": "涉及雄激素受体抑制剂这类药",
                            "gnrh_agonist": "涉及促性腺激素释放激素类注射药"}[cls])
    s += min(class_s, W["class_cap"])
    cont = bool(prof.get("continence")) and bool(_hits(hay, TERMS["continence"]))
    if cont:
        s += W["continence"]
        reasons.append("涉及术后控尿和盆底训练")
    if disease and prof.get("phase") and _hits(hay, TERMS["phase"].get(prof["phase"], [])):
        s += W["phase"]
        reasons.append(f"和他所处的{prof['phase']}阶段有关")
    if disease and prof.get("stage") and _hits(hay, TERMS["stage"].get(prof["stage"], [])):
        s += W["stage"]
        reasons.append("和他的病情分期有关")
    for c in prof.get("comorbid", []):
        if (disease or drug_s) and _hits(hay, TERMS["comorbid"].get(c, [])):
            s += W["comorbid"]
            reasons.append(f"提到{c}")
    for t in interests:
        if _hits(hay, TERMS["interest_topics"].get(t, [])):
            s += W["interest"]
            reasons.append(f"他关心{t}")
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
    conn = _conn()
    new = []
    for it in items:
        row = conn.execute("SELECT item_id FROM frontier_items WHERE item_id=?", (it["item_id"],)).fetchone()
        if row:
            continue
        conn.execute("INSERT INTO frontier_items(item_id, raw_json, fetched_at) VALUES (?,?,?)",
                     (it["item_id"], json.dumps(it, ensure_ascii=False), clock.iso()))
        new.append(it)
    return new


def get_item(item_id: str) -> dict | None:
    row = _conn().execute("SELECT raw_json FROM frontier_items WHERE item_id=?", (item_id,)).fetchone()
    return json.loads(row["raw_json"]) if row else None


def stored_items(max_age_days: int = 8) -> list[dict]:
    cut = clock.now() - timedelta(days=max_age_days)
    out = []
    for row in _conn().execute("SELECT raw_json FROM frontier_items"):
        it = json.loads(row["raw_json"])
        pub = _parse_dt(it.get("published_at"))
        if pub is None or pub >= cut:
            out.append(it)
    return out


def _json_col(item_id: str, col: str) -> dict:
    row = _conn().execute(f"SELECT {col} FROM frontier_items WHERE item_id=?", (item_id,)).fetchone()
    return json.loads(row[0]) if row and row[0] else {}


def _save_col(item_id: str, col: str, value: dict) -> None:
    _conn().execute(f"UPDATE frontier_items SET {col}=? WHERE item_id=?", (json.dumps(value, ensure_ascii=False), item_id))


# --------------------------------------------------------------------------- LLM check and rewrite

def _json_obj(text: str):
    m = re.search(r"\{.*\}|\[.*\]", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except ValueError:
        return None


async def llm_check(item: dict, prof: dict, interests: list[str]) -> dict:
    """yes/no + why, cached per item + patient profile hash."""
    key = f"{prof['patient']}:{profile_hash(prof, interests)}"
    cache = _json_col(item["item_id"], "relevance_json")
    if key in cache:
        return cache[key]
    desc = (f"患者：男，68 岁，前列腺癌根治术后，处于{prof.get('phase') or '术后'}阶段，"
            f"在用药物类别：{'、'.join(prof.get('classes') or []) or '未知'}（具体药：{'、'.join(prof.get('drugs') or [])}），"
            f"正在恢复控尿，合并{'、'.join(prof.get('comorbid') or []) or '无'}。")
    msgs = [{"role": "system", "content": "你是医学资讯筛选员。只判断这条资讯是否直接涉及这位患者的疾病、用药或康复。只输出一行 JSON，不要任何其他文字，不要思考过程：{\"yes\": true或false, \"why\": \"不超过 30 字的中文理由\"}。"},
            {"role": "user", "content": f"{desc}\n资讯标题：{item['title']}\n导读：{item.get('summary') or ''}"}]
    out = await llm_chat(msgs, 600)
    m = re.search(r'"yes"\s*:\s*"?(true|false)', out, re.I)
    if not m:
        return {"yes": False, "why": "模型没有给出明确判断"}  # not cached: asked again next time
    why = re.search(r'"why"\s*:\s*"([^"]*)', out)
    verdict = {"yes": m.group(1).lower() == "true", "why": (why.group(1) if why else "")[:80]}
    cache[key] = verdict
    _save_col(item["item_id"], "relevance_json", cache)
    return verdict


last_reject = ""
_SENT_SPLIT = re.compile(r"(?<=[。！？!?])")


def validate_rewrite(text: str) -> tuple[list[str] | None, str]:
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
        if len(s) > 90 or len(s) < 6:
            return None, "sentence length"
        if not re.search(r"[。！？]$", s):
            sents[sents.index(s)] = s + "。"
        if "http" in s.lower():
            return None, "link inside a sentence"
        for w in TERMS["banned_words"]:
            if w in s.lower():
                return None, f"banned word {w}"
        for p in TERMS["advice_patterns"]:
            if p in s:
                return None, f"advice wording {p}"
    return sents, ""


async def rewrite(item: dict) -> dict | None:
    """Three plain sentences, cached per item; None when the model cannot produce a valid one (item skipped)."""
    cached = _json_col(item["item_id"], "rewrite_json")
    if cached.get("sentences"):
        return cached
    base = [{"role": "system", "content": "你把医学研究进展改写成给老年患者看的大白话。严格写三句中文，每句不超过 50 字，只说研究做了什么、发现了什么、证据有多确定；不要给任何建议、不要出现“建议”“请”“应该”“停药”“服用”等词；不要写链接。只输出这三句话。"},
            {"role": "user", "content": f"标题：{item['title']}\n导读：{item.get('summary') or ''}\n来源：{item.get('source') or ''}"}]
    reason = ""
    for attempt in range(2):
        msgs = list(base)
        if attempt:
            msgs.append({"role": "user", "content": f"上次不合格（{reason}）。请重写：正好三句，不含建议和禁用词。"})
        sents, reason = validate_rewrite(await llm_chat(msgs, 2000))
        if sents:
            rec = {"sentences": sents, "made_at": clock.iso()}
            _save_col(item["item_id"], "rewrite_json", rec)
            return rec
    log.info("rewrite rejected for %s: %s", item["item_id"], reason)
    global last_reject
    last_reject = reason
    return None


# --------------------------------------------------------------------------- pacing and pushes

_busy: set[str] = set()


def set_busy(patient: str, busy: bool) -> None:
    """S1 calls this while a task (booking, recognition, long answer) is running for the patient."""
    (_busy.add if busy else _busy.discard)(patient)


def is_busy(patient: str) -> bool:
    return patient in _busy


def in_quiet_hours(now: datetime | None = None) -> bool:
    n = now or clock.now()
    hm = (n.hour, n.minute)
    return hm >= QUIET_START or hm < QUIET_END


def daily_cap(patient: str, now: datetime | None = None) -> int:
    n = now or clock.now()
    since = (n - timedelta(days=LESS_DAYS)).isoformat(timespec="seconds")
    row = _conn().execute("SELECT 1 FROM frontier_prefs WHERE patient=? AND kind='less' AND created_at>=? LIMIT 1", (patient, since)).fetchone()
    return max(1, DAILY_CAP // 2) if row else DAILY_CAP


def blocked_topics(patient: str) -> set[str]:
    return {r[0] for r in _conn().execute("SELECT topic FROM frontier_prefs WHERE patient=? AND kind='not_this_kind' AND topic IS NOT NULL", (patient,))}


def pushes_on(patient: str, day: date) -> list[dict]:
    rows = _conn().execute(
        "SELECT p.item_id, p.pushed_at, p.feedback, m.card_id, m.topic, m.score, m.why, m.sentences_json FROM frontier_pushes p "
        "LEFT JOIN frontier_push_meta m ON m.patient=p.patient AND m.item_id=p.item_id WHERE p.patient=? ORDER BY p.pushed_at", (patient,)).fetchall()
    return [dict(r) for r in rows if (r["pushed_at"] or "")[:10] == day.isoformat()]


def _make_card(patient: str, title: str, data: dict) -> str:
    from ..appapi import cards
    return cards.create(patient, "push.news", title, data)


def _post_message(patient: str, speak: str, prompt_hint: str, card: str) -> int:
    from ..appapi import inbox
    return inbox.post(patient, "news", speak, prompt_hint, card=card)


async def push_cycle(patient: str, now: datetime | None = None) -> list[dict]:
    """Try to push at most one item. Returns the pushes made (0 or 1)."""
    n = now or clock.now()
    if is_busy(patient) or in_quiet_hours(n):
        return []
    todays = pushes_on(patient, n.date())
    if len(todays) >= daily_cap(patient, n):
        return []
    if todays and (n - _parse_dt(todays[-1]["pushed_at"])) < timedelta(hours=MIN_PUSH_GAP_H):
        return []
    prof = profile_for(patient)
    interests = await interests_of(patient)
    blocked = blocked_topics(patient)
    pushed_ids = {r[0] for r in _conn().execute("SELECT item_id FROM frontier_pushes WHERE patient=?", (patient,))}
    cands = []
    for it in stored_items():
        if it["item_id"] in pushed_ids:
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
            rw = await rewrite(it)
        except Unavailable as e:
            log.info("push deferred, model unavailable: %s", e)
            return []
        if not rw:
            continue
        return [await _do_push(patient, it, sc, verdict, rw, n)]
    return []


async def _do_push(patient: str, it: dict, sc: dict, verdict: dict, rw: dict, n: datetime) -> dict:
    pub = _parse_dt(it.get("published_at"))
    data = {"item_id": it["item_id"], "sentences": rw["sentences"],
            "source": {"name": it.get("source") or "", "url": it.get("url") or "", "date": pub.date().isoformat() if pub else None},
            "disclaimer": DISCLAIMER}
    card = _make_card(patient, "给你看看一条新进展", data)  # all-or-nothing: no card or message, no push row
    speak = "我看到一条和你有关的新进展：" + rw["sentences"][0]
    hint = ("这是一条已经改写好的公开研究进展，不是治疗建议。用两三句大白话告诉他，说明出处（" + (it.get("source") or "") +
            "），不要给用药或治疗建议；他问细节时可以用 news_search 再查。")
    _post_message(patient, speak, hint, card)
    conn = _conn()
    conn.execute("INSERT OR REPLACE INTO frontier_pushes(patient, item_id, pushed_at, feedback) VALUES (?,?,?,NULL)", (patient, it["item_id"], clock.iso(n)))
    conn.execute("INSERT OR REPLACE INTO frontier_push_meta(patient, item_id, card_id, topic, score, why, sentences_json) VALUES (?,?,?,?,?,?,?)",
                 (patient, it["item_id"], card, sc["topic"], sc["score"], "；".join(sc["reasons"]), json.dumps(rw["sentences"], ensure_ascii=False)))
    bus.publish({"kind": "xiaoyin.news_push", "source": "system", "actor": {"type": "frontier", "id": it["item_id"]},
                 "target": {"type": "patient", "id": patient}, "data": {"item_id": it["item_id"], "title": it["title"]},
                 "text": "小茵推送了一条前沿进展", "counts": []})
    return {"patient": patient, "item_id": it["item_id"], "card": card}


# --------------------------------------------------------------------------- population estimate

_shares: dict | None = None


def _pop_shares() -> dict:
    """Shares from the seed portrait and cohort (used when population exposes no count function)."""
    global _shares
    if _shares is not None:
        return _shares
    sh = {"on_drug": 0.7, "surgery": 0.6, "continence": 0.5, "drug": {}, "total": CONFIG.pop_n}
    try:
        port = json.loads((ROOT / "data" / "seed" / "portrait.sample.json").read_text(encoding="utf-8"))
        total = port["totalPatients"]
        dist = {d["field"]: d for d in port["distributions"]}
        p2 = dist["point_2"]
        sh["on_drug"] = p2["fieldCount"] / total
        counts = {i["value"]: i["count"] for i in p2["items"]}
        for d in TERMS["drugs"]:
            sh["drug"][d["key"]] = sum(counts.get(v, 0) for v in d["portrait_values"]) / total
        coh = json.loads((ROOT / "data" / "seed" / "cohort.json").read_text(encoding="utf-8"))["patients"]
        sh["surgery"] = sum(1 for p in coh if p["groups"].get("surgery")) / len(coh)
        sh["continence"] = sum(1 for p in coh if p["groups"].get("continence_cohort")) / len(coh)
    except (OSError, ValueError, KeyError) as e:
        log.warning("portrait shares fallback: %s", e)
    _shares = sh
    return sh


def population_relevance(item: dict) -> dict:
    """How many patients the item concerns. Uses `population.count_relevant` when S2 exposes it, else an
    estimate = total patients x portrait share of the matching drugs / continence cohort / surgery group."""
    try:
        from .. import population
        fn = getattr(population, "count_relevant", None)
        if fn:
            return {"relevant": int(fn(item)), "basis": "population"}
    except Exception:
        pass
    sh = _pop_shares()
    hay = _hay(item)
    shares = [0.0]
    disease = bool(_hits(hay, TERMS["disease"]))
    drug_hits = [d for d in TERMS["drugs"] if _hits(hay, d["terms"])]
    if drug_hits:
        shares.append(min(1.0, sum(sh["drug"].get(d["key"], 0) for d in drug_hits)))
    for cls, terms in TERMS["classes"].items():
        if disease and _hits(hay, terms):
            keys = [d["key"] for d in TERMS["drugs"] if d["class"] == cls or cls == "adt"]
            shares.append(min(1.0, sum(sh["drug"].get(k, 0) for k in keys)))
    if _hits(hay, TERMS["continence"]) and disease:
        shares.append(sh["continence"])
    if disease:
        shares.append(sh["surgery"] * 0.5)
    if not disease and not drug_hits:
        shares = [0.0]
    return {"relevant": int(round(sh["total"] * max(shares))), "basis": "portrait_share_estimate"}


def publish_event(item: dict, pushed: int) -> dict | None:
    rel = population_relevance(item)
    if rel["relevant"] <= 0:
        return None
    return bus.publish({"kind": "frontier.publish", "source": "system", "actor": {"type": "frontier", "id": item["item_id"]},
                        "data": {"item_id": item["item_id"], "title": item["title"], "relevant": rel["relevant"], "pushed": pushed,
                                 "relevant_basis": rel["basis"]},
                        "text": f"一条新的前沿进展触达了 {rel['relevant']} 位患者" + ("（估计）" if rel["basis"] != "population" else ""),
                        "counts": []})


# --------------------------------------------------------------------------- poller

_last_poll_sim: datetime | None = None
_last_poll_wall = 0.0


async def poll_once(force: bool = False) -> list[dict]:
    """Pull recent items, store them, push for live patients, emit frontier.publish per new item."""
    global _last_poll_sim, _last_poll_wall
    now_s, now_w = clock.now(), time.time()
    if not force and _last_poll_sim is not None:
        if (now_s - _last_poll_sim) < timedelta(minutes=POLL_SIM_MIN) or (now_w - _last_poll_wall) < POLL_WALL_MIN * 60:
            return []
    _last_poll_sim, _last_poll_wall = now_s, now_w
    try:
        items = await adapter().recent(now_s - timedelta(days=7), 200)
    except Unavailable as e:
        log.warning("frontier poll skipped: %s", e)
        return []
    new = upsert_items(items)
    pushed_by_item: dict[str, int] = {}
    for p in LIVE_PATIENTS:
        try:
            for push in await push_cycle(p):
                pushed_by_item[push["item_id"]] = pushed_by_item.get(push["item_id"], 0) + 1
        except Exception:
            log.exception("push cycle failed")
    for it in new:
        publish_event(it, pushed_by_item.get(it["item_id"], 0))
    return new


async def poll_loop() -> None:
    advanced = asyncio.Event()
    clock.on_advance(lambda old, new: advanced.set())
    while True:
        try:
            await poll_once()
            if advanced.is_set():  # time machine jump: pacing may allow pushes now, no extra platform call
                advanced.clear()
                for p in LIVE_PATIENTS:
                    await push_cycle(p)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("frontier poller error")
        await asyncio.sleep(10)


_registered = False


def register() -> None:
    """Register the poller with the app (idempotent)."""
    global _registered
    if _registered:
        return
    _registered = True
    from .. import app
    app.register_startup(poll_loop)


# --------------------------------------------------------------------------- reads used by tools and pages

def _card_item(it: dict, rw: dict, sc: dict | None = None) -> dict:
    pub = _parse_dt(it.get("published_at"))
    out = {"item_id": it["item_id"], "title": it["title"], "sentences": rw["sentences"],
           "source": {"name": it.get("source") or "", "url": it.get("url") or "", "date": pub.date().isoformat() if pub else None}}
    if sc:
        out["why"] = "；".join(sc["reasons"])
    return out


async def search_for(patient: str, query: str | None, limit: int = 3) -> list[dict]:
    """Relevant, checked and rewritten items for the patient. Raises Unavailable when upstream/model is down."""
    prof = profile_for(patient)
    interests = await interests_of(patient)
    if query:
        found = await adapter().search(query, 30)
        upsert_items(found)
        pool = found
    else:
        pool = stored_items()
    scored = []
    for it in pool:
        sc = score_item(it, prof, interests)
        if sc["relevant"]:
            scored.append((sc["score"], it, sc))
    scored.sort(key=lambda t: t[0], reverse=True)
    out = []
    for _, it, sc in scored[: max(limit * 2, 4)]:
        if len(out) >= limit:
            break
        if not (await llm_check(it, prof, interests))["yes"]:
            continue
        rw = await rewrite(it)
        if rw:
            out.append(_card_item(it, rw, sc))
    return out


def todays_pushes(patient: str) -> list[dict]:
    out = []
    for r in pushes_on(patient, clock.today()):
        it = get_item(r["item_id"])
        if not it or not r["sentences_json"]:
            continue
        d = _card_item(it, {"sentences": json.loads(r["sentences_json"])})
        d.update({"card": r["card_id"], "pushed_at": r["pushed_at"], "feedback": r["feedback"]})
        out.append(d)
    return out


def foryou_view(patient: str, limit: int = 50) -> list[dict]:
    """Pushed items for the 给你看看 page, newest first."""
    rows = _conn().execute(
        "SELECT p.item_id, p.pushed_at, p.feedback, m.card_id, m.topic, m.why, m.sentences_json FROM frontier_pushes p "
        "JOIN frontier_push_meta m ON m.patient=p.patient AND m.item_id=p.item_id WHERE p.patient=? ORDER BY p.pushed_at DESC LIMIT ?",
        (patient, limit)).fetchall()
    out = []
    for r in rows:
        it = get_item(r["item_id"])
        if not it:
            continue
        d = _card_item(it, {"sentences": json.loads(r["sentences_json"])})
        d.update({"card": r["card_id"], "pushed_at": r["pushed_at"], "feedback": r["feedback"], "topic": r["topic"], "disclaimer": DISCLAIMER})
        out.append(d)
    return out


def record_feedback(patient: str, feedback: str, item_id: str | None) -> dict:
    conn = _conn()
    if not item_id:
        row = conn.execute("SELECT item_id FROM frontier_pushes WHERE patient=? ORDER BY pushed_at DESC LIMIT 1", (patient,)).fetchone()
        item_id = row[0] if row else None
    elif not conn.execute("SELECT 1 FROM frontier_pushes WHERE patient=? AND item_id=?", (patient, item_id)).fetchone():
        raise KeyError(item_id)
    topic = None
    if item_id:
        m = conn.execute("SELECT topic FROM frontier_push_meta WHERE patient=? AND item_id=?", (patient, item_id)).fetchone()
        topic = m[0] if m else None
        conn.execute("UPDATE frontier_pushes SET feedback=? WHERE patient=? AND item_id=?", (feedback, patient, item_id))
    if feedback in ("less", "not_this_kind"):
        dup = conn.execute("SELECT 1 FROM frontier_prefs WHERE patient=? AND kind=? AND COALESCE(topic,'')=COALESCE(?,'') AND created_at>=?",
                           (patient, feedback, topic, clock.iso(clock.now() - timedelta(hours=1)))).fetchone()
        if not dup:
            conn.execute("INSERT INTO frontier_prefs(patient, kind, topic, item_id, created_at) VALUES (?,?,?,?,?)",
                         (patient, feedback, topic if feedback == "not_this_kind" else None, item_id, clock.iso()))
    return {"item_id": item_id, "topic": topic, "daily_cap": daily_cap(patient)}
