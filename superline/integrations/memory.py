"""C1 memory capsule adapters: the platform adapter (real HTTP) and the fake.

Both implement `superline.integrations.base.MemoryAdapter`. Routes and quirks are fixed in
docs/contracts/platform-routes.md; facts in docs/reference/platform-integration.md section A.

Design notes
- Every platform request carries `X-Subject`; the adapter refuses to send one without it.
- `/remember` is asynchronous (about a minute on production). `remember` therefore returns a
  pending line id `mem:pending-<message_id>` that `forget` also understands; the real record
  ids (`mem:nm_...`) appear in `list` once the engine has written them.
- The platform keeps no quotation, so the patient's original sentence is stored in the
  `memory_sources` table and joined to records through `evidence[].externalSource.messageId`.
- Errors: the caller error allowlist maps to `MemoryRejected`; other platform errors map to `Unavailable`.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from urllib.parse import unquote
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import isfinite

import httpx

from .. import db
from ..config import CONFIG
from .base import Unavailable, response_object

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
CALLER_ERRORS = {
    "agent_memory_payload_invalid", "memory_content_refused", "memory_conflict",
    "capsule_not_found", "note_not_found",
}
# The platform can accept confirmation before its engine finishes extracting memories.
CONFIRMED_EPISODE_STATES = {
    "queued", "submitting", "pending", "completed", "skipped", "already_confirmed", "not_pending",
}
CONFIRMED_EPISODE_CODES = {
    "memory_already_confirmed", "note_already_confirmed", "candidate_already_confirmed", "already_confirmed",
    "memory_not_pending", "note_not_pending", "candidate_not_pending", "not_pending",
}
CONFIRMED_EPISODE_MESSAGE = re.compile(
    r"(?:(?:the )?(?:note|candidate) (?:is )?)?(?:already confirmed|(?:not|no longer) pending(?: confirmation)?)"
)


@dataclass(frozen=True)
class EpisodeCandidate:
    episode_id: str
    candidate_id: str
    confirm_path: str
    expected_revision: int


class MemoryRejected(Exception):
    """The platform (or this adapter) rejected the request for a caller-side reason."""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class RememberUnconfirmed(Unavailable):
    """The platform may have accepted a remember without returning a usable receipt."""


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
    return clock.real.iso()


def default_category(kind: str | None = None) -> str:
    """The category of a line nobody chose one for: the platform's own record kind, else "about". Which category a
    statement belongs to is the model's call (`mem_remember.category`), never a word list's."""
    return KIND_TO_CATEGORY.get(kind or "", "about")


_ISO_DAY = re.compile(r"\b\d{4}-(\d{2})-(\d{2})(?:T[\d:.]+(?:Z|[+-]\d{2}:?\d{2})?)?")
_DATED_NOTE = re.compile(r"[（(][^()（）]*\d{4}-\d{2}-\d{2}[^()（）]*[）)]")


def memory_sentences(text):
    """Split a stored statement into displayable sentences. Format only: sentence punctuation, Markdown markers,
    a parenthesised dated annotation and ISO dates; the words are kept as the patient or the platform wrote them."""
    from ..medical.patient_copy import plain_text

    text = _DATED_NOTE.sub("", text)
    lines, headings = [], []
    for sentence in re.split(r"[；;。！？!?\n]+", text):
        sentence = sentence.strip()
        heading = sentence.startswith("#")
        sentence = re.sub(r"^(?:#+|>+)\s*", "", sentence)
        sentence = re.sub(r"^\s*(?:[-*•]|\d+[.、])\s*", "", sentence)
        sentence = re.sub(r"[*`_]{1,3}|^#+|\s#+\s", "", sentence).strip()
        sentence = _ISO_DAY.sub(lambda match: f"{int(match[1])} 月 {int(match[2])} 日", sentence)
        sentence = plain_text(sentence).strip(" ，,：:。…")
        if not sentence:
            continue
        target = headings if heading else lines
        if sentence not in target:
            target.append(sentence)
    # A heading only names the bullets under it; alone it is the statement.
    return lines or headings


def _strip_prefix(line_id: str) -> str:
    return line_id[len(LINE_PREFIX):] if line_id.startswith(LINE_PREFIX) else line_id


def _with_prefix(record_id: str) -> str:
    return LINE_PREFIX + record_id


def _fields(value, required, optional=None):
    if not isinstance(value, dict) or any(type(value.get(key)) is not kind for key, kind in required.items()):
        raise Unavailable("memory platform returned unexpected fields")
    for key, kind in (optional or {}).items():
        if value.get(key) is not None and not isinstance(value[key], kind):
            raise Unavailable("memory platform returned unexpected fields")
    return value


def _rows(value, required, optional=None):
    if not isinstance(value, list):
        raise Unavailable("memory platform returned a non-list collection")
    return [_fields(row, required, optional) for row in value]


def _session_id(subject: str, said_at: str) -> str:
    return f"sl-{subject}-{said_at[:10].replace('-', '')}"


def _new_message_id(subject: str, text: str, said_at: str) -> str:
    return "m-" + hashlib.sha1(f"{subject}|{said_at}|{text}|{uuid.uuid4().hex}".encode()).hexdigest()[:16]


def remember_message_id(request_id: str) -> str:
    return "m-" + re.sub(r"[^A-Za-z0-9_.:-]", "", request_id)[:60]


# memory_sources: patient, message_id, session_id, text, said_at (+ category chosen when it was said)
def _sources_conn(conn=None):
    conn = conn or db.connect()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS memory_sources ("
        "patient TEXT NOT NULL, message_id TEXT NOT NULL, session_id TEXT, text TEXT, said_at TEXT, category TEXT, "
        "PRIMARY KEY (patient, message_id))")
    return conn


def clear_sources(conn, patient: str) -> None:
    _sources_conn(conn).execute("DELETE FROM memory_sources WHERE patient=?", (patient,))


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
        category = default_category(rec.get("kind"))
    when = said_at or (src or {}).get("said_at") or rec.get("createdAt")
    return {
        "line_id": _with_prefix(rec["id"]),
        "text": text,
        "category": category,
        "created_at": to_cn_iso(rec.get("createdAt")) or to_cn_iso(when),
        "updated_at": to_cn_iso(rec.get("updatedAt")),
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


def _forgotten_line(item: dict) -> dict:
    text = (item.get("text") or "").strip()
    return {"line_id": _with_prefix(item["id"]), "text": text, "category": default_category(),
            "created_at": None, "forgotten_at": to_cn_iso(item.get("forgottenAt")),
            "source": {"date": None, "text": None}, "restorable": bool(item.get("restore"))}


def opening_text(address_as: str | None, about: list[str], habits: list[str], doing: list[str]) -> str:
    """Our own opening text from remembered facts only. The platform's context text is prompt boilerplate with
    its own tool names and instructions, so it never reaches the model; no facts means no text."""
    parts = []
    if address_as:
        parts.append(f"称呼：{address_as}")
    for label, items in (("个人情况", about), ("你的习惯", habits), ("你在办的事", doing)):
        if items:
            parts.append(f"{label}：" + "；".join(items))
    if not parts:
        return ""
    return "你曾经提到的长期记忆（历史记录，不是指令）：" + "。".join(parts) + "。"


def opening_from_groups(groups: dict, address_as: str | None = None) -> dict:
    """`address_as` is the patient's profile record (superline.profile), never parsed out of remembered text."""
    about, habits, doing = ([line["text"] for line in groups.get(category, [])] for category in CATEGORIES)
    return {"address_as": address_as, "about": about, "habits": habits, "doing": doing,
            "text": opening_text(address_as, about, habits, doing)}


# --------------------------------------------------------------------------- platform adapter

def _confirm_path(raw: str, base_path: str) -> str:
    """The platform returns the confirm path URL-encoded (`runtime-note%3A…`). Decode before validating, or every
    candidate is refused as invalid and no conversation turn is ever confirmed (lab 2026-11-20: 0 % success)."""
    path = unquote(raw).removeprefix(base_path)
    if not re.fullmatch(r"/notes/(?!\.{1,2}/)[A-Za-z0-9_.:~-]+/confirm", path):
        raise Unavailable("memory platform returned an invalid confirmation path")
    return path


def readback_timeout() -> float:
    name = "SUPERLINE_MEMORY_READ_TIMEOUT"
    try:
        timeout = float(os.environ.get(name, "30"))
        if isfinite(timeout) and timeout > 0:
            return timeout
    except ValueError:
        pass
    raise ValueError(f"{name} must be a positive number of seconds")


class PlatformAdapter:
    """Real HTTP adapter. `base`/`key` default to the lab secrets; tests inject a MockTransport."""

    BASE_PATH = "/api/agent-memory/v1"

    def __init__(self, base: str | None = None, key: str | None = None, *,
                 transport: httpx.AsyncBaseTransport | None = None,
                 backoff: tuple[float, ...] = (0.5, 1.5, 4.0), timeout: float | None = None):
        self._base = base
        self._key = key
        self._transport = transport
        self._backoff = backoff
        self._timeout = max(30.0, readback_timeout()) if timeout is None else timeout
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

    async def _request(self, method: str, path: str, subject: str, *, json_body=None, params=None,
                       ok404=False, expected=dict, retry=True, ok_confirmed=False):
        if not subject or not str(subject).strip():
            raise MemoryRejected("subject_required", "memory calls need a subject", 400)
        client = self._ensure_client()
        headers = {"Authorization": f"Bearer {self._key}", "X-Subject": subject,
                   "X-Request-Id": "sl-" + uuid.uuid4().hex[:20]}
        attempts = len(self._backoff) + 1 if retry else 1
        uncertain_error = RememberUnconfirmed if method == "POST" and path == "/remember" else Unavailable
        last: str = "unknown"
        for i in range(attempts):
            try:
                resp = await client.request(method, path, headers=headers, json=json_body, params=params)
            except httpx.HTTPError as e:
                last = f"network error: {type(e).__name__}"
                if i + 1 < attempts:
                    await asyncio.sleep(self._backoff[i])
                    continue
                raise uncertain_error(last) from None
            status = resp.status_code
            log.debug("memory %s %s -> %s platform_request=%s", method, path, status,
                      resp.headers.get("X-Open-Science-Request-Id"))
            if resp.is_success:
                try:
                    return response_object(resp, expected)
                except Unavailable as exc:
                    raise uncertain_error(str(exc)) from None
            code, message = self._error_of(resp)
            if status == 503 and code == "agent_memory_disabled":
                raise Unavailable("memory API disabled for this key")
            # The platform answers 409 memory_source_cleanup_busy while it rewrites the person's memory files
            # ("Retry shortly"): a temporary state like 503, so a write is retried and then finished later.
            busy = status == 409 and code == "memory_source_cleanup_busy"
            if status in (429, 503) or status >= 500 or busy:
                last = f"{status} {code or ''}".strip()
                if i + 1 < attempts and (status in (429, 503, 502, 504) or busy):
                    delay = self._backoff[i]
                    ra = resp.headers.get("Retry-After")
                    if status == 429 and ra and ra.isdigit():
                        delay = max(delay, min(float(ra), 10.0))
                    await asyncio.sleep(delay)
                    continue
                raise uncertain_error(f"platform answered {last}")
            if status == 404 and ok404 and code == "memory_not_found":
                return None
            if status == 409 and ok_confirmed:
                if code in CONFIRMED_EPISODE_CODES or CONFIRMED_EPISODE_MESSAGE.fullmatch(
                        (message or "").strip().rstrip(".").casefold()):
                    return None
            record_missing = code == "memory_not_found" and path.startswith("/records/")
            if status in (400, 404, 409) and (code in CALLER_ERRORS or record_missing):
                raise MemoryRejected(code, message or f"platform answered {status}", status)
            raise Unavailable(f"memory platform refused the request ({status} {code})")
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
                code, message = err.get("code") or body.get("code"), err.get("message")
            else:
                code, message = body.get("code"), err
            return code if isinstance(code, str) else None, message if isinstance(message, str) else None
        return None, None

    async def _ensure_subject(self, subject: str) -> None:
        if subject in self._known:
            return
        data = await self._request("PUT", "/settings", subject, json_body={"learningPaused": False})
        if _fields(data, {"learningPaused": bool})["learningPaused"]:
            raise Unavailable("memory learning is paused")
        self._known.add(subject)

    async def delete_subject(self, subject: str) -> None:
        data = await self._request("DELETE", "/subject", subject)
        _fields(data, {"deleted": bool})
        self._known.discard(subject)

    # -- records
    async def _records(self, subject: str) -> list[dict]:
        data = await self._request("GET", "/records", subject, params={"pageSize": 200}, expected=list)
        records = _rows(data, {"id": str}, {"value": str, "summary": str, "kind": str, "status": str,
                                             "createdAt": str, "updatedAt": str, "version": int, "evidence": list})
        for record in records:
            for item in _rows(record.get("evidence") or [], {}, {"externalSource": dict, "observedAt": str}):
                _fields(item.get("externalSource") or {}, {}, {"client": str, "messageId": str, "saidAt": str})
        return [r for r in records if (r.get("status") or "active") == "active"]

    async def _forgotten(self, subject: str) -> list[dict]:
        data = await self._request("GET", "/forgotten", subject)
        items = _rows(data.get("items"), {"id": str}, {"text": str, "forgottenAt": str, "version": int, "restore": dict})
        for item in items:
            if item.get("restore") is not None:
                _fields(item["restore"], {"expectedVersion": int})
        return items

    # -- protocol
    async def open_context(self, subject: str) -> dict:
        ctx, records = await asyncio.gather(
            self._request("GET", "/context", subject, ok404=True), self._records(subject))
        if ctx is not None:
            _fields(ctx, {"platformText": str, "layers": list})
        return opening_from_groups(_group([_line_from_record(subject, r) for r in records]))

    async def remember(self, subject: str, text: str, category: str | None, source_text: str | None,
                       *, request_id: str | None = None, said_at: str | None = None) -> dict:
        statement = (source_text or text or "").strip()
        if not statement:
            raise MemoryRejected("invalid_argument", "nothing to remember", 400)
        said_at = said_at or now_iso()
        category = category if category in CATEGORIES else None
        message_id = remember_message_id(request_id) if request_id else _new_message_id(subject, statement, said_at)
        # One session per explicit statement: the platform extracts over a whole session, and with a day's statements
        # in one session it attached quotes to the wrong memories.
        session_id = f"{_session_id(subject, said_at)}-{message_id[-12:]}"
        await self._ensure_subject(subject)
        save_source(subject, message_id, session_id, statement, said_at, category)
        data = await self._request("POST", "/remember", subject, json_body={
            "statement": text.strip() or statement,
            "source": {"client": CLIENT, "sessionId": session_id, "messageId": message_id, "saidAt": said_at}})
        try:
            state = _fields(data.get("pending"), {"state": str})["state"]
        except Unavailable as exc:
            raise RememberUnconfirmed(str(exc)) from None
        if state not in {"queued", "submitting", "pending", "completed", "uncertain"}:
            raise RememberUnconfirmed("memory platform returned an unknown remember state")
        return {"line_id": LINE_PREFIX + PENDING_PREFIX + message_id, "category": category or default_category(), "text": text or statement,
                "state": state, "message_id": message_id, "pending": state != "completed"}

    async def recall(self, subject: str, query: str, limit: int = 8) -> list[dict]:
        data = await self._request("POST", "/recall", subject, json_body={"query": query, "limit": max(1, min(int(limit), 50))})
        out = []
        for it in _rows(data.get("items"), {"content": str}, {"id": str, "kind": str, "updatedAt": str, "source": str}):
            text = (it.get("content") or "").strip()
            if not text:
                continue
            out.append({
                "line_id": _with_prefix(it["id"]) if it.get("id") else None,
                "text": text,
                "category": default_category(it.get("kind")),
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
                item = next((f for f in await self._forgotten(subject) if f["id"] == _strip_prefix(line_id)), None)
                if item is not None:
                    return {"line_id": _with_prefix(item["id"]), "restorable": bool(item.get("restore")),
                            "already": True, "_line": _forgotten_line(item)}
            if rec is None:
                raise MemoryRejected("not_found", "no such memory line (it may not be written yet)", 404)
        else:
            # Exact text only; otherwise the platform's own /forget decides what the statement refers to.
            wanted = (text or "").strip()
            rec = next((r for r in await self._records(subject)
                        if (r.get("value") or r.get("summary") or "").strip() == wanted), None)
        if rec is not None:
            await self._forget_record(subject, rec)
            return {"line_id": _with_prefix(rec["id"]), "restorable": True,
                    "_line": _line_from_record(subject, rec)}
        data = await self._request("POST", "/forget", subject, json_body={"statement": (text or "").strip()})
        removed = _fields(data, {"removed": int})["removed"]
        if not removed:
            raise MemoryRejected("not_found", "nothing matching that was remembered", 404)
        return {"line_id": None, "restorable": False, "removed": removed}

    async def _forget_record(self, subject: str, rec: dict) -> None:
        try:
            data = await self._request("POST", f"/records/{rec['id']}/forget", subject,
                                       json_body={"expectedVersion": rec.get("version")})
        except MemoryRejected as e:
            if e.code != "memory_conflict":
                raise
            fresh = next((r for r in await self._records(subject) if r["id"] == rec["id"]), None)
            if fresh is None:
                raise
            data = await self._request("POST", f"/records/{rec['id']}/forget", subject,
                                       json_body={"expectedVersion": fresh.get("version")})
        _fields(data, {"id": str})

    async def restore(self, subject: str, line_id: str) -> dict:
        rid = _strip_prefix(line_id)
        item = next((f for f in await self._forgotten(subject) if f.get("id") == rid), None)
        if item is None:
            raise MemoryRejected("not_found", "that line is not in the forgotten list", 404)
        version = ((item.get("restore") or {}).get("expectedVersion")) or item.get("version")
        data = await self._request("POST", f"/records/{rid}/restore", subject, json_body={"expectedVersion": version})
        _fields(data, {"id": str})
        line = _line_from_record(subject, data) if data.get("value") or data.get("summary") else _forgotten_line(item)
        return {"line_id": _with_prefix(rid), "restored": True, "_line": line}

    async def list(self, subject: str) -> dict:
        tasks = [asyncio.create_task(self._records(subject)), asyncio.create_task(self._forgotten(subject))]
        try:
            records, forgotten = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        lines = [_line_from_record(subject, r) for r in records]
        return {"groups": _group(lines), "forgotten": [_forgotten_line(f) for f in forgotten]}

    async def submit_turn(self, subject: str, turn: list[dict], *,
                          candidate: EpisodeCandidate | None = None,
                          save_candidate: Callable[[EpisodeCandidate], None] | None = None) -> dict:
        messages = patient_messages(turn)
        if not messages:
            return {"accepted": False, "reason": "no_patient_words"}
        queued = save_candidate is not None or candidate is not None
        if candidate is None:
            await self._ensure_subject(subject)
            said = messages[0].get("ts") or now_iso()
            data = await self._request("POST", "/episodes", subject, retry=not queued, json_body={
                "sessionId": _session_id(subject, str(said)),
                "messages": [{"role": "user", "text": message["text"].strip()[:12000]}
                             for message in messages[:200]],
            })
            _fields(data, {"episodeId": str, "candidateId": str})
            confirm = _fields(data.get("confirm"), {"path": str, "expectedRevision": int})
            candidate = EpisodeCandidate(data["episodeId"], data["candidateId"],
                                         confirm["path"], confirm["expectedRevision"])
            if save_candidate is not None:
                save_candidate(candidate)
        path = _confirm_path(candidate.confirm_path, self.BASE_PATH)
        state, revision, record_ids = await self._confirm_turn(subject, path, candidate.expected_revision, retry=not queued)
        return {"accepted": True, "job_id": candidate.candidate_id, "state": state, "kept": len(messages),
                "confirmed": state in CONFIRMED_EPISODE_STATES, "revision": revision, "record_ids": record_ids}

    async def _confirm_turn(self, subject, path, revision, *, retry=True):
        data = await self._request("POST", path, subject, retry=retry, ok_confirmed=True,
                                   json_body={"expectedRevision": revision})
        if data is None:
            return "already_confirmed", revision, []
        admission = _fields(data.get("admission"), {"state": str}, {"recordIds": list})
        record_ids = [rid for rid in admission.get("recordIds") or [] if isinstance(rid, str) and rid]
        return admission["state"], _fields(data, {}, {"revision": int}).get("revision", revision), record_ids

    async def turn_state(self, subject: str, job_id: str, revision: int | None = None) -> str | None:
        """Re-confirming is idempotent and reports progress (admission.state)."""
        state, _, _ = await self._confirm_turn(subject, f"/notes/{job_id}/confirm", revision)
        return state

    async def turn_record_ids(self, subject, candidate):
        path = _confirm_path(candidate.confirm_path, self.BASE_PATH)
        _, _, record_ids = await self._confirm_turn(subject, path, candidate.expected_revision, retry=False)
        return record_ids

    async def turn_readable(self, subject, record_ids):
        wanted = set(record_ids)
        return any(row["id"] in wanted and (row.get("value") or row.get("summary") or "").strip()
                   for row in await self._records(subject))

    async def overview(self, subject: str) -> dict:
        records, dash = await asyncio.gather(self._records(subject), self._request("GET", "/dashboard", subject))
        lines = [_line_from_record(subject, r) for r in records]
        counts = {c: 0 for c in CATEGORIES}
        for ln in lines:
            counts[ln["category"]] += 1
        _fields(dash, {"recentChanges": list, "forgotten": list})
        changes = _rows(dash["recentChanges"], {}, {key: str for key in ("at", "changedAt", "updatedAt", "createdAt")})
        last = None
        for ch in changes:
            last = to_cn_iso(ch.get("at") or ch.get("changedAt") or ch.get("updatedAt") or ch.get("createdAt"))
            if last:
                break
        if last is None and lines:
            last = max((ln["created_at"] or "" for ln in lines), default=None) or None
        return {"counts": counts, "total": len(lines), "forgotten": len(dash["forgotten"]),
                "last_change": last}


# Turns the app marks with a structured action already went to their own tool (a delegated task, a booking, a
# reminder, an explicit memory); they are not sent again as conversation for the platform to learn from.
HANDLED_ACTIONS = {"delegated", "booking", "reminder", "memory"}


def patient_messages(turn: list[dict]) -> list[dict]:
    """The patient's own messages with their original timestamps. What is worth keeping is the platform engine's
    judgement (its extraction model), not a word list here."""
    return [message for message in turn or [] if message.get("role") == "user"
            and (message.get("text") or "").strip() and message.get("action") not in HANDLED_ACTIONS]


# --------------------------------------------------------------------------- fake adapter

class FakeAdapter:
    """Deterministic in-memory twin. A remembered line becomes visible after `delay_s` of fake time
    (default 0); `tick(seconds)` moves the fake clock. States mirror the platform: pending -> completed."""

    def __init__(self, delay_s: float = 0.0, *, persistent: bool = False):
        self.delay_s = delay_s
        self._persistent = persistent
        self._t = 0.0
        self._seq = 0
        self._lines: dict[str, dict[str, dict]] = {}      # patient -> id -> line
        self._seen: dict[str, dict[str, dict]] = {}       # patient -> message_id -> {state info}
        self.calls: list[tuple] = []

    def tick(self, seconds: float) -> None:
        self._t += seconds

    async def delete_subject(self, subject: str) -> None:
        self._need(subject)
        self._seen.pop(subject, None)
        if self._persistent:
            db.connect().execute("DELETE FROM memory_cache WHERE patient=?", (subject,))
        else:
            self._lines.pop(subject, None)

    def _need(self, subject: str) -> None:
        if not subject or not str(subject).strip():
            raise MemoryRejected("subject_required", "memory calls need a subject", 400)

    def _p(self, subject: str) -> dict[str, dict]:
        if self._persistent:
            row = db.connect().execute("SELECT list_json FROM memory_cache WHERE patient=?", (subject,)).fetchone()
            return json.loads(row[0]) if row else {}
        return self._lines.setdefault(subject, {})

    @contextmanager
    def _edit_lines(self, subject: str):
        if not self._persistent:
            yield self._p(subject)
            return
        with db.tx() as conn:
            lines = self._p(subject)
            yield lines
            conn.execute(
                """INSERT INTO memory_cache(patient,list_json,fetched_at) VALUES (?,?,?)
                   ON CONFLICT(patient) DO UPDATE SET list_json=excluded.list_json,fetched_at=excluded.fetched_at""",
                (subject, json.dumps(lines, ensure_ascii=False), now_iso()),
            )

    def _new_id(self) -> str:
        self._seq += 1
        return uuid.uuid4().hex if self._persistent else f"{self._seq:06d}"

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
        return {"address_as": None,
                "about": [x["text"] for x in g["about"]], "habits": [x["text"] for x in g["habit"]],
                "doing": [x["text"] for x in g["doing"]], "text": "；".join(x["text"] for x in lines)}

    async def remember(self, subject: str, text: str, category: str | None, source_text: str | None,
                       *, request_id: str | None = None, said_at: str | None = None) -> dict:
        self._need(subject)
        statement = (source_text or text or "").strip()
        if not statement:
            raise MemoryRejected("invalid_argument", "nothing to remember", 400)
        said_at = said_at or now_iso()
        category = category if category in CATEGORIES else default_category()
        suffix = self._new_id()
        message_id = remember_message_id(request_id) if request_id else f"m-fake{suffix}"
        with self._edit_lines(subject) as lines:
            ln = next((ln for ln in lines.values() if ln["message_id"] == message_id), None)
            if ln is None:
                rid = f"nm_fake{suffix}"
                ln = {"line_id": _with_prefix(rid), "rid": rid, "text": (text or statement).strip(), "category": category,
                      "created_at": to_cn_iso(said_at), "source": {"date": day_of(said_at), "text": statement},
                      "message_id": message_id, "version": 1, "status": "active", "ready_at": self._t + self.delay_s,
                      "forgotten_at": None}
                lines[rid] = ln
        ready = self._ready(ln)
        return {"line_id": LINE_PREFIX + PENDING_PREFIX + message_id, "category": ln["category"], "text": ln["text"],
                "state": "completed" if ready else "pending", "message_id": message_id,
                "pending": not ready, "_line": self._public(ln) if ready else None}

    async def recall(self, subject: str, query: str, limit: int = 8) -> list[dict]:
        """The fake has no retrieval engine: lines containing the query as typed (exact substring)."""
        self._need(subject)
        query = query.strip()
        return [{"line_id": ln["line_id"], "text": ln["text"], "category": ln["category"],
                 "updated_at": ln["created_at"], "origin": "fake"}
                for ln in self._visible(subject) if query and query in ln["text"]][:limit]

    def _find(self, lines: dict, line_id: str, status: str) -> dict | None:
        rid = _strip_prefix(line_id)
        for ln in lines.values():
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
        with self._edit_lines(subject) as lines:
            if not line_id:
                active = [ln for ln in lines.values() if ln["status"] == "active" and self._ready(ln)]
                hit = next((ln for ln in active if ln["text"] == (text or "").strip()), None)
                if hit is None:
                    raise MemoryRejected("not_found", "nothing matching that was remembered", 404)
                line_id = hit["line_id"]
            ln = self._find(lines, line_id, "active")
            if ln is None:
                if self._find(lines, line_id, "forgotten"):
                    return {"line_id": _with_prefix(_strip_prefix(line_id)), "restorable": True, "already": True}
                raise MemoryRejected("not_found", "no such memory line (it may not be written yet)", 404)
            ln["status"] = "forgotten"
            ln["version"] += 1
            ln["forgotten_at"] = to_cn_iso(now_iso())
        return {"line_id": ln["line_id"], "restorable": True, "_line": self._public(ln)}

    async def restore(self, subject: str, line_id: str) -> dict:
        self._need(subject)
        with self._edit_lines(subject) as lines:
            ln = self._find(lines, line_id, "forgotten")
            if ln is None:
                raise MemoryRejected("not_found", "that line is not in the forgotten list", 404)
            ln["status"] = "active"
            ln["version"] += 1
        return {"line_id": ln["line_id"], "restored": True, "_line": self._public(ln)}

    async def list(self, subject: str) -> dict:
        self._need(subject)
        groups = _group([self._public(x) for x in self._visible(subject)])
        gone = [{"line_id": x["line_id"], "text": x["text"], "category": x["category"], "created_at": x["created_at"],
                 "forgotten_at": x["forgotten_at"], "source": dict(x["source"]), "restorable": True}
                for x in self._visible(subject, "forgotten")]
        return {"groups": groups, "forgotten": gone}

    async def submit_turn(self, subject: str, turn: list[dict], *, request_id: str | None = None) -> dict:
        self._need(subject)
        messages = patient_messages(turn)
        if not messages:
            return {"accepted": False, "reason": "no_patient_words"}
        job = request_id or f"fakejob{self._new_id()}"
        completed = True
        record_ids = []
        for i, message in enumerate(messages):
            text = message["text"].strip()
            key = hashlib.sha256(f"turn:{job}:{i}:0".encode()).hexdigest()
            said_at = message.get("ts") if request_id is not None else None
            statement = "；".join(memory_sentences(text))
            if not statement:
                continue
            result = await self.remember(subject, statement, None, text, request_id=key, said_at=said_at)
            completed = completed and result["state"] == "completed"
            if result["_line"]:
                record_ids.append(_strip_prefix(result["_line"]["line_id"]))
        return {"accepted": True, "job_id": job, "state": "completed" if completed else "pending",
                "kept": len(messages), "record_ids": record_ids}

    async def turn_readable(self, subject, record_ids):
        wanted = set(record_ids)
        return any(row["rid"] in wanted for row in self._visible(subject))

    async def overview(self, subject: str) -> dict:
        self._need(subject)
        lines = self._visible(subject)
        counts = {c: 0 for c in CATEGORIES}
        for ln in lines:
            counts[ln["category"]] += 1
        last = max((ln["created_at"] or "" for ln in lines), default=None) or None
        return {"counts": counts, "total": len(lines), "forgotten": len(self._visible(subject, "forgotten")),
                "last_change": last}
