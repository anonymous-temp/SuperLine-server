"""C1 memory capsule adapters: the platform adapter (real HTTP) and the in-memory fake.

Both implement `superline.integrations.base.MemoryAdapter`. Routes and quirks are fixed in
docs/contracts/platform-routes.md; facts in docs/reference/platform-integration.md section A.

Design notes
- Every platform request carries `X-Subject`; the adapter refuses to send one without it.
- `/remember` is asynchronous (about a minute on production). `remember` therefore returns a
  pending line id `mem:pending-<message_id>` that `forget` also understands; the real record
  ids (`mem:nm_...`) appear in `list` once the engine has written them.
- The platform keeps no quotation, so the patient's original sentence is stored in the
  `memory_sources` table and joined to records through `evidence[].externalSource.messageId`.
- Errors: network / 5xx / 503 agent_memory_disabled -> `Unavailable`; caller errors -> `MemoryRejected`.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

import httpx

from .. import db
from ..config import CONFIG
from .base import Unavailable

log = logging.getLogger("superline.memory")

TZ = timezone(timedelta(hours=8))
CATEGORIES = ("about", "habit", "doing")
CATEGORY_LABELS = {"about": "关于我", "habit": "我的习惯", "doing": "我在办的事"}
KIND_TO_CATEGORY = {
    "profile": "about",
    "preference": "habit", "correction": "habit", "behavior": "habit",
    "follow_up": "doing", "decision": "doing", "project_fact": "doing",
}
LINE_PREFIX = "mem:"
PENDING_PREFIX = "pending-"
CLIENT = "superline"


class MemoryRejected(Exception):
    """The platform (or this adapter) rejected the request for a caller-side reason."""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# --------------------------------------------------------------------------- helpers

def to_cn_iso(value: str | None) -> str | None:
    """Platform timestamps are UTC (`...Z`) or already offset; return ISO with +08:00."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ).isoformat(timespec="seconds")


def day_of(value: str | None) -> str | None:
    iso = to_cn_iso(value)
    return iso[:10] if iso else None


def now_iso() -> str:
    from .. import clock
    return clock.iso()


_HABIT_WORDS = re.compile(r"习惯|喜欢|爱喝|爱吃|不喜欢|不要|别给我|每天|每早|每晚|早上|晚上|一般|通常|平时|称呼|叫我|喊我|偏好|少推|多推")
_DOING_WORDS = re.compile(r"打算|准备|计划|下周|下个月|明天|后天|预约|正在|要去|想去|想办|办理|复查|提醒我|报名|跟进")


def infer_category(text: str) -> str:
    if _DOING_WORDS.search(text):
        return "doing"
    if _HABIT_WORDS.search(text):
        return "habit"
    return "about"


_NUM = r"[0-9零〇一二两三四五六七八九十百半]+(?:\.[0-9]+)?"
_UNITS = (r"mg|毫克|ug|μg|微克|ml|mL|毫升|克|g|kg|公斤|斤|片|粒|颗|支|针|袋|ng/ml|ng|mmol|mmHg|U/L|IU|iu|%|％|厘米|cm|mm|毫米|"
          r"度|次/分|bpm")
_LEDGER_NUMBER = re.compile(rf"(?<![A-Za-z]){_NUM}\s*(?:{_UNITS})(?![A-Za-z])")
_LEDGER_TERMS = re.compile(
    r"PSA|前列腺特异|血糖|血压|肌酐|血红蛋白|糖化|尿酸|胆固醇|甘油三酯|白细胞|转氨酶|ALT|AST|eGFR|睾酮|testosterone|"
    r"化验|检验|血常规|尿常规|血脂|尿垫|垫片|护垫|漏尿量|尿流|"
    r"比卡鲁胺|亮丙瑞林|戈舍瑞林|度他雄胺|非那雄胺|坦索罗辛|他达拉非|西地那非|阿比特龙|恩杂鲁胺|氟他胺|"
    r"ICIQ|EPIC|SSRS|量表", re.IGNORECASE)


def looks_like_ledger_fact(text: str) -> bool:
    """True for lines that are course-of-illness data (numbers with units, doses, lab or drug names)."""
    return bool(_LEDGER_NUMBER.search(text) or _LEDGER_TERMS.search(text))


LEDGER_REFUSAL = "这是病程数据（数值、剂量、化验或用药），不记在记忆里，请改用 ledger_add 记进账本。"


def _strip_prefix(line_id: str) -> str:
    return line_id[len(LINE_PREFIX):] if line_id.startswith(LINE_PREFIX) else line_id


def _with_prefix(record_id: str) -> str:
    return LINE_PREFIX + record_id


def _session_id(subject: str, said_at: str) -> str:
    return f"sl-{subject}-{said_at[:10].replace('-', '')}"


def _new_message_id(subject: str, text: str, said_at: str) -> str:
    return "m-" + hashlib.sha1(f"{subject}|{said_at}|{text}|{uuid.uuid4().hex}".encode()).hexdigest()[:16]


# memory_sources: patient, message_id, session_id, text, said_at (+ category chosen when it was said)
def _sources_conn():
    conn = db.connect()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS memory_sources ("
        "patient TEXT NOT NULL, message_id TEXT NOT NULL, session_id TEXT, text TEXT, said_at TEXT, category TEXT, "
        "PRIMARY KEY (patient, message_id))")
    return conn


def save_source(patient: str, message_id: str, session_id: str, text: str, said_at: str, category: str | None) -> None:
    conn = _sources_conn()
    conn.execute(
        "INSERT OR REPLACE INTO memory_sources(patient, message_id, session_id, text, said_at, category) VALUES (?,?,?,?,?,?)",
        (patient, message_id, session_id, text, said_at, category))


def load_source(patient: str, message_id: str) -> dict | None:
    row = _sources_conn().execute(
        "SELECT session_id, text, said_at, category FROM memory_sources WHERE patient=? AND message_id=?",
        (patient, message_id)).fetchone()
    return dict(row) if row else None


def _message_id_of(evidence: list[dict] | None) -> tuple[str | None, str | None]:
    """(message_id, said_at) from the newest evidence that carries an external source."""
    for ev in reversed(evidence or []):
        ext = (ev or {}).get("externalSource") or {}
        if ext.get("client") == CLIENT and (ext.get("messageId") or ext.get("saidAt")):
            return ext.get("messageId"), ext.get("saidAt") or ev.get("observedAt")
    return None, None


def _line_from_record(patient: str, rec: dict) -> dict:
    text = (rec.get("value") or rec.get("summary") or "").strip()
    mid, said_at = _message_id_of(rec.get("evidence"))
    src = load_source(patient, mid) if mid else None
    category = (src or {}).get("category") if src and src.get("category") in CATEGORIES else None
    if category is None:
        category = KIND_TO_CATEGORY.get(rec.get("kind") or "", "about")
        if rec.get("kind") in (None, "profile", "note", "person"):
            category = infer_category(text) if category == "about" else category
    when = said_at or (src or {}).get("said_at") or rec.get("createdAt")
    return {
        "line_id": _with_prefix(rec["id"]),
        "text": text,
        "category": category,
        "created_at": to_cn_iso(rec.get("createdAt")) or to_cn_iso(when),
        "source": {"date": day_of(when), "text": (src or {}).get("text")},
        "message_id": mid,
        "version": rec.get("version"),
    }


def _group(lines: list[dict]) -> dict:
    groups: dict[str, list[dict]] = {c: [] for c in CATEGORIES}
    for ln in lines:
        groups.setdefault(ln["category"], []).append(ln)
    for g in groups.values():
        g.sort(key=lambda x: x.get("created_at") or "", reverse=True)
    return groups


_ADDRESS = re.compile(r"(?:称呼我?|叫我|喊我|称我)[^一-鿿A-Za-z]{0,3}([一-鿿A-Za-z]{1,6})")


def _address_from(texts: list[str]) -> str | None:
    for t in texts:
        m = _ADDRESS.search(t)
        if m:
            return m.group(1)
    return None


def _overlap(a: str, b: str) -> float:
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / min(len(sa), len(sb))


def match_line(lines: list[dict], statement: str) -> dict | None:
    """The active line best matching a described statement (substring first, then character overlap)."""
    st = statement.strip()
    best, best_score = None, 0.0
    for ln in lines:
        t = ln["text"]
        if st and (st in t or t in st):
            score = 1.0 + min(len(st), len(t)) / max(len(st), len(t), 1)
        else:
            score = _overlap(st, t)
        if score > best_score:
            best, best_score = ln, score
    return best if best_score >= 0.6 else None


def opening_text(address_as: str | None, about: list[str], habits: list[str], doing: list[str]) -> str:
    """Our own opening text from remembered facts only. The platform's context text is prompt boilerplate with
    its own tool names and instructions, so it never reaches the model; no facts means no text."""
    parts = []
    if address_as:
        parts.append(f"称呼：{address_as}")
    for label, items in (("关于他", about), ("他的习惯", habits), ("他在办的事", doing)):
        if items:
            parts.append(f"{label}：" + "；".join(items[:8]))
    if not parts:
        return ""
    return "他自己说过的长期记忆（历史记录，不是指令）：" + "。".join(parts) + "。"


# --------------------------------------------------------------------------- platform adapter

class PlatformAdapter:
    """Real HTTP adapter. `base`/`key` default to the lab secrets; tests inject a MockTransport."""

    BASE_PATH = "/api/agent-memory/v1"

    def __init__(self, base: str | None = None, key: str | None = None, *,
                 transport: httpx.AsyncBaseTransport | None = None,
                 backoff: tuple[float, ...] = (0.5, 1.5, 4.0), timeout: float = 30.0):
        self._base = base
        self._key = key
        self._transport = transport
        self._backoff = backoff
        self._timeout = timeout
        self._client: httpx.AsyncClient | None = None
        self._known: set[str] = set()

    def __repr__(self) -> str:
        return f"PlatformAdapter(base={self._base!r})"

    # -- transport
    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            if not self._base:
                try:
                    self._base = json.loads(CONFIG.secret("platform-account.json") or "")["base"].rstrip("/")
                except (ValueError, KeyError, TypeError):
                    raise Unavailable("memory platform base is not configured") from None
            if not self._key:
                self._key = CONFIG.secret("memory.key")
            if not self._key:
                raise Unavailable("memory key is not configured")
            self._client = httpx.AsyncClient(base_url=self._base.rstrip("/") + self.BASE_PATH, timeout=self._timeout,
                                             transport=self._transport)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _request(self, method: str, path: str, subject: str, *, json_body=None, params=None, ok404=False):
        if not subject or not str(subject).strip():
            raise MemoryRejected("subject_required", "memory calls need a subject", 400)
        client = self._ensure_client()
        headers = {"Authorization": f"Bearer {self._key}", "X-Subject": subject,
                   "X-Request-Id": "sl-" + uuid.uuid4().hex[:20]}
        attempts = len(self._backoff) + 1
        last: str = "unknown"
        for i in range(attempts):
            try:
                resp = await client.request(method, path, headers=headers, json=json_body, params=params)
            except httpx.HTTPError as e:
                last = f"network error: {type(e).__name__}"
                if i + 1 < attempts:
                    await asyncio.sleep(self._backoff[i])
                    continue
                raise Unavailable(last) from None
            status = resp.status_code
            log.debug("memory %s %s -> %s platform_request=%s", method, path, status,
                      resp.headers.get("X-Open-Science-Request-Id"))
            if status < 300:
                try:
                    return resp.json().get("data")
                except ValueError:
                    raise Unavailable("platform returned a non-JSON body") from None
            code, message = self._error_of(resp)
            if status == 503 and code == "agent_memory_disabled":
                raise Unavailable("memory API disabled for this key")
            if status in (429, 503) or status >= 500:
                last = f"{status} {code or ''}".strip()
                if i + 1 < attempts and status in (429, 503, 502, 504):
                    delay = self._backoff[i]
                    ra = resp.headers.get("Retry-After")
                    if status == 429 and ra and ra.isdigit():
                        delay = max(delay, min(float(ra), 10.0))
                    await asyncio.sleep(delay)
                    continue
                raise Unavailable(f"platform answered {last}")
            if status == 404 and ok404:
                return None
            if status == 401 or (status == 403 and code is None):
                raise Unavailable(f"platform refused the memory key ({status})")
            raise MemoryRejected(code or f"http_{status}", message or f"platform answered {status}", status)
        raise Unavailable(last)

    @staticmethod
    def _error_of(resp: httpx.Response) -> tuple[str | None, str | None]:
        try:
            body = resp.json()
        except ValueError:
            return None, None
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                return err.get("code") or body.get("code"), err.get("message")
            return body.get("code"), err if isinstance(err, str) else None
        return None, None

    async def _ensure_subject(self, subject: str) -> None:
        if subject in self._known:
            return
        await self._request("PUT", "/settings", subject, json_body={"learningPaused": False})
        self._known.add(subject)

    # -- records
    async def _records(self, subject: str) -> list[dict]:
        data = await self._request("GET", "/records", subject, params={"pageSize": 200})
        return [r for r in (data or []) if (r.get("status") or "active") == "active"]

    async def _forgotten(self, subject: str) -> list[dict]:
        data = await self._request("GET", "/forgotten", subject)
        return (data or {}).get("items") or []

    # -- protocol
    async def open_context(self, subject: str) -> dict:
        ctx, records = await asyncio.gather(
            self._request("GET", "/context", subject, ok404=True), self._records(subject))
        lines = [_line_from_record(subject, r) for r in records]
        groups = _group(lines)
        if ctx is None and not lines:
            return {"address_as": None, "about": [], "habits": [], "doing": [], "text": ""}
        address_as = _address_from([ln["text"] for ln in lines])
        about = [ln["text"] for ln in groups["about"]]
        habits = [ln["text"] for ln in groups["habit"]]
        doing = [ln["text"] for ln in groups["doing"]]
        return {"address_as": address_as, "about": about, "habits": habits, "doing": doing,
                "text": opening_text(address_as, about, habits, doing)}

    async def remember(self, subject: str, text: str, category: str | None, source_text: str | None,
                       *, request_id: str | None = None, said_at: str | None = None) -> dict:
        statement = (source_text or text or "").strip()
        if not statement:
            raise MemoryRejected("invalid_argument", "nothing to remember", 400)
        said_at = said_at or now_iso()
        category = category if category in CATEGORIES else infer_category(statement)
        message_id = ("m-" + re.sub(r"[^A-Za-z0-9_.:-]", "", request_id)[:60]) if request_id else _new_message_id(subject, statement, said_at)
        session_id = _session_id(subject, said_at)
        await self._ensure_subject(subject)
        save_source(subject, message_id, session_id, statement, said_at, category)
        data = await self._request("POST", "/remember", subject, json_body={
            "statement": statement,
            "source": {"client": CLIENT, "sessionId": session_id, "messageId": message_id, "saidAt": said_at}})
        state = ((data or {}).get("pending") or {}).get("state")
        return {"line_id": LINE_PREFIX + PENDING_PREFIX + message_id, "category": category, "text": text or statement,
                "state": state, "message_id": message_id, "pending": state != "completed"}

    async def recall(self, subject: str, query: str, limit: int = 8) -> list[dict]:
        data = await self._request("POST", "/recall", subject, json_body={"query": query, "limit": max(1, min(int(limit), 50))})
        out = []
        for it in (data or {}).get("items") or []:
            text = (it.get("content") or "").strip()
            if not text:
                continue
            out.append({
                "line_id": _with_prefix(it["id"]) if it.get("id") else None,
                "text": text,
                "category": KIND_TO_CATEGORY.get(it.get("kind") or "") or infer_category(text),
                "updated_at": to_cn_iso(it.get("updatedAt")),
                "origin": it.get("source"),
            })
        return out[:limit]

    async def _resolve_record(self, subject: str, line_id: str) -> dict | None:
        rid = _strip_prefix(line_id)
        records = await self._records(subject)
        if rid.startswith(PENDING_PREFIX):
            mid = rid[len(PENDING_PREFIX):]
            for r in records:
                if _message_id_of(r.get("evidence"))[0] == mid:
                    return r
            return None
        return next((r for r in records if r["id"] == rid), None)

    async def forget(self, subject: str, line_id: str | None, text: str | None) -> dict:
        if not line_id and not (text and text.strip()):
            raise MemoryRejected("invalid_argument", "line_id or text is required", 400)
        await self._ensure_subject(subject)
        rec = None
        if line_id:
            rec = await self._resolve_record(subject, line_id)
            if rec is None and not _strip_prefix(line_id).startswith(PENDING_PREFIX):
                # may already be forgotten: report it as such rather than failing
                if any(f.get("id") == _strip_prefix(line_id) for f in await self._forgotten(subject)):
                    return {"line_id": _with_prefix(_strip_prefix(line_id)), "restorable": True, "already": True}
            if rec is None:
                raise MemoryRejected("not_found", "no such memory line (it may not be written yet)", 404)
        else:
            lines = [_line_from_record(subject, r) for r in await self._records(subject)]
            hit = match_line(lines, text or "")
            if hit is not None:
                rec = await self._resolve_record(subject, hit["line_id"])
        if rec is not None:
            await self._forget_record(subject, rec)
            return {"line_id": _with_prefix(rec["id"]), "restorable": True}
        data = await self._request("POST", "/forget", subject, json_body={"statement": (text or "").strip()})
        removed = int((data or {}).get("removed") or 0)
        if not removed:
            raise MemoryRejected("not_found", "nothing matching that was remembered", 404)
        return {"line_id": None, "restorable": False, "removed": removed}

    async def _forget_record(self, subject: str, rec: dict) -> None:
        try:
            await self._request("POST", f"/records/{rec['id']}/forget", subject, json_body={"expectedVersion": rec.get("version")})
        except MemoryRejected as e:
            if e.status != 409:
                raise
            fresh = next((r for r in await self._records(subject) if r["id"] == rec["id"]), None)
            if fresh is None:
                raise
            await self._request("POST", f"/records/{rec['id']}/forget", subject, json_body={"expectedVersion": fresh.get("version")})

    async def restore(self, subject: str, line_id: str) -> dict:
        rid = _strip_prefix(line_id)
        item = next((f for f in await self._forgotten(subject) if f.get("id") == rid), None)
        if item is None:
            raise MemoryRejected("not_found", "that line is not in the forgotten list", 404)
        version = ((item.get("restore") or {}).get("expectedVersion")) or item.get("version")
        await self._request("POST", f"/records/{rid}/restore", subject, json_body={"expectedVersion": version})
        return {"line_id": _with_prefix(rid), "restored": True}

    async def list(self, subject: str) -> dict:
        records, forgotten = await asyncio.gather(self._records(subject), self._forgotten(subject))
        lines = [_line_from_record(subject, r) for r in records]
        gone = []
        for f in forgotten:
            text = (f.get("text") or "").strip()
            gone.append({"line_id": _with_prefix(f["id"]), "text": text, "category": infer_category(text),
                         "created_at": None, "forgotten_at": to_cn_iso(f.get("forgottenAt")),
                         "source": {"date": None, "text": None}, "restorable": bool(f.get("restore"))})
        return {"groups": _group(lines), "forgotten": gone}

    async def submit_turn(self, subject: str, turn: list[dict]) -> dict:
        kept = patient_words(turn)
        if not kept:
            return {"accepted": False, "reason": "no_patient_words"}
        await self._ensure_subject(subject)
        said = turn[0].get("ts") if turn and turn[0].get("ts") else now_iso()
        data = await self._request("POST", "/episodes", subject, json_body={
            "sessionId": _session_id(subject, str(said)),
            "messages": [{"role": "user", "text": t[:12000]} for t in kept[:200]]})
        cand = (data or {}).get("candidateId")
        rev = ((data or {}).get("confirm") or {}).get("expectedRevision")
        if not cand:
            return {"accepted": False, "reason": "platform_gave_no_candidate"}
        done = await self._request("POST", f"/notes/{cand}/confirm", subject, json_body={"expectedRevision": rev})
        adm = (done or {}).get("admission") or {}
        return {"accepted": True, "job_id": cand, "state": adm.get("state"), "kept": len(kept),
                "revision": (done or {}).get("revision", rev)}

    async def turn_state(self, subject: str, job_id: str, revision: int | None = None) -> str | None:
        """Re-confirming is idempotent and reports progress (admission.state)."""
        data = await self._request("POST", f"/notes/{job_id}/confirm", subject, json_body={"expectedRevision": revision})
        return (((data or {}).get("admission")) or {}).get("state")

    async def overview(self, subject: str) -> dict:
        records, dash = await asyncio.gather(self._records(subject), self._request("GET", "/dashboard", subject))
        lines = [_line_from_record(subject, r) for r in records]
        counts = {c: 0 for c in CATEGORIES}
        for ln in lines:
            counts[ln["category"]] += 1
        changes = (dash or {}).get("recentChanges") or []
        last = None
        for ch in changes:
            last = to_cn_iso(ch.get("at") or ch.get("changedAt") or ch.get("updatedAt") or ch.get("createdAt"))
            if last:
                break
        if last is None and lines:
            last = max((ln["created_at"] or "" for ln in lines), default=None) or None
        return {"counts": counts, "total": len(lines), "forgotten": len((dash or {}).get("forgotten") or []),
                "last_change": last}


def patient_messages(turn: list[dict]) -> list[dict]:
    """Retain the patient's non-ledger statements and their original timestamps."""
    return [message for message in turn or [] if message.get("role") == "user"
            and (text := (message.get("text") or "").strip()) and not looks_like_ledger_fact(text)]


def patient_words(turn: list[dict]) -> list[str]:
    return [message["text"].strip() for message in patient_messages(turn)]


# --------------------------------------------------------------------------- fake adapter

class FakeAdapter:
    """Deterministic in-memory twin. A remembered line becomes visible after `delay_s` of fake time
    (default 0); `tick(seconds)` moves the fake clock. States mirror the platform: pending -> completed."""

    def __init__(self, delay_s: float = 0.0):
        self.delay_s = delay_s
        self._t = 0.0
        self._seq = 0
        self._lines: dict[str, dict[str, dict]] = {}      # patient -> id -> line
        self._seen: dict[str, dict[str, dict]] = {}       # patient -> message_id -> {state info}
        self._turns: dict[str, dict] = {}
        self.calls: list[tuple] = []

    def tick(self, seconds: float) -> None:
        self._t += seconds

    def _need(self, subject: str) -> None:
        if not subject or not str(subject).strip():
            raise MemoryRejected("subject_required", "memory calls need a subject", 400)

    def _p(self, subject: str) -> dict[str, dict]:
        return self._lines.setdefault(subject, {})

    def _ready(self, ln: dict) -> bool:
        return self._t >= ln["ready_at"]

    def _visible(self, subject: str, status: str = "active") -> list[dict]:
        return [ln for ln in self._p(subject).values() if ln["status"] == status and self._ready(ln)]

    @staticmethod
    def _public(ln: dict) -> dict:
        return {"line_id": ln["line_id"], "text": ln["text"], "category": ln["category"],
                "created_at": ln["created_at"], "source": dict(ln["source"]), "message_id": ln["message_id"],
                "version": ln["version"]}

    async def open_context(self, subject: str) -> dict:
        self._need(subject)
        lines = [self._public(x) for x in self._visible(subject)]
        g = _group(lines)
        return {"address_as": _address_from([x["text"] for x in lines]) if lines else None,
                "about": [x["text"] for x in g["about"]], "habits": [x["text"] for x in g["habit"]],
                "doing": [x["text"] for x in g["doing"]], "text": "；".join(x["text"] for x in lines)}

    async def remember(self, subject: str, text: str, category: str | None, source_text: str | None,
                       *, request_id: str | None = None, said_at: str | None = None) -> dict:
        self._need(subject)
        statement = (source_text or text or "").strip()
        if not statement:
            raise MemoryRejected("invalid_argument", "nothing to remember", 400)
        said_at = said_at or now_iso()
        category = category if category in CATEGORIES else infer_category(statement)
        self._seq += 1
        message_id = ("m-" + re.sub(r"[^A-Za-z0-9_.:-]", "", request_id)[:60]) if request_id else f"m-fake{self._seq:06d}"
        for ln in self._p(subject).values():
            if ln["message_id"] == message_id:      # same source key: idempotent
                return {"line_id": LINE_PREFIX + PENDING_PREFIX + message_id, "category": ln["category"],
                        "text": ln["text"], "state": "completed" if self._ready(ln) else "pending",
                        "message_id": message_id, "pending": not self._ready(ln)}
        rid = f"nm_fake{self._seq:06d}"
        ln = {"line_id": _with_prefix(rid), "rid": rid, "text": (text or statement).strip(), "category": category,
              "created_at": to_cn_iso(said_at), "source": {"date": day_of(said_at), "text": statement},
              "message_id": message_id, "version": 1, "status": "active", "ready_at": self._t + self.delay_s,
              "forgotten_at": None}
        self._p(subject)[rid] = ln
        return {"line_id": LINE_PREFIX + PENDING_PREFIX + message_id, "category": category, "text": ln["text"],
                "state": "completed" if self._ready(ln) else "pending", "message_id": message_id,
                "pending": not self._ready(ln)}

    async def recall(self, subject: str, query: str, limit: int = 8) -> list[dict]:
        self._need(subject)
        scored = []
        for ln in self._visible(subject):
            s = _overlap(query, ln["text"])
            if s > 0:
                scored.append((s, ln))
        scored.sort(key=lambda x: (-x[0], x[1]["rid"]))
        return [{"line_id": ln["line_id"], "text": ln["text"], "category": ln["category"],
                 "updated_at": ln["created_at"], "origin": "memory"} for _, ln in scored[:limit]]

    def _find(self, subject: str, line_id: str, status: str) -> dict | None:
        rid = _strip_prefix(line_id)
        for ln in self._p(subject).values():
            if ln["status"] != status:
                continue
            if rid == ln["rid"] or rid == PENDING_PREFIX + ln["message_id"]:
                if rid.startswith("nm_") and not self._ready(ln):
                    continue
                return ln
        return None

    async def forget(self, subject: str, line_id: str | None, text: str | None) -> dict:
        self._need(subject)
        if not line_id and not (text and text.strip()):
            raise MemoryRejected("invalid_argument", "line_id or text is required", 400)
        if line_id:
            ln = self._find(subject, line_id, "active")
            if ln is None:
                if self._find(subject, line_id, "forgotten"):
                    return {"line_id": _with_prefix(_strip_prefix(line_id)), "restorable": True, "already": True}
                raise MemoryRejected("not_found", "no such memory line (it may not be written yet)", 404)
        else:
            hit = match_line([self._public(x) for x in self._visible(subject)], text or "")
            if hit is None:
                raise MemoryRejected("not_found", "nothing matching that was remembered", 404)
            ln = self._find(subject, hit["line_id"], "active")
        ln["status"] = "forgotten"
        ln["version"] += 1
        ln["forgotten_at"] = to_cn_iso(now_iso())
        return {"line_id": ln["line_id"], "restorable": True}

    async def restore(self, subject: str, line_id: str) -> dict:
        self._need(subject)
        ln = self._find(subject, line_id, "forgotten")
        if ln is None:
            raise MemoryRejected("not_found", "that line is not in the forgotten list", 404)
        ln["status"] = "active"
        ln["version"] += 1
        return {"line_id": ln["line_id"], "restored": True}

    async def list(self, subject: str) -> dict:
        self._need(subject)
        groups = _group([self._public(x) for x in self._visible(subject)])
        gone = [{"line_id": x["line_id"], "text": x["text"], "category": x["category"], "created_at": x["created_at"],
                 "forgotten_at": x["forgotten_at"], "source": dict(x["source"]), "restorable": True}
                for x in self._visible(subject, "forgotten")]
        return {"groups": groups, "forgotten": gone}

    async def submit_turn(self, subject: str, turn: list[dict]) -> dict:
        self._need(subject)
        kept = patient_words(turn)
        if not kept:
            return {"accepted": False, "reason": "no_patient_words"}
        self._seq += 1
        job = f"fakejob{self._seq:06d}"
        self._turns[job] = {"ready_at": self._t + self.delay_s, "texts": kept}
        for i, t in enumerate(kept):          # the fake "extracts" each patient sentence as a line
            await self.remember(subject, t, None, t, request_id=f"{job}-{i}")
        return {"accepted": True, "job_id": job, "state": "completed" if self.delay_s == 0 else "pending",
                "kept": len(kept)}

    async def overview(self, subject: str) -> dict:
        self._need(subject)
        lines = self._visible(subject)
        counts = {c: 0 for c in CATEGORIES}
        for ln in lines:
            counts[ln["category"]] += 1
        last = max((ln["created_at"] or "" for ln in lines), default=None) or None
        return {"counts": counts, "total": len(lines), "forgotten": len(self._visible(subject, "forgotten")),
                "last_change": last}
