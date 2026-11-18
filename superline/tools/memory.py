"""C1 tool handlers: mem_open, mem_remember, mem_recall, mem_forget, mem_list (docs/contracts/04-tools.md).

Also the in-process functions other packages call:
  `await submit_turn_for(patient, turn)`   POST /app/v1/turns (S1)
  `await memory_view(patient)`             我的记忆 page and operator memory API (S4)
  `await orbit_view(patient)`              star-map orbit view (V2)
Handlers are registered lazily: when S1's registry exists they are registered at import time,
otherwise the commander calls `register_all()` after merging.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from .. import bus, clock
from ..integrations import base
from ..integrations.base import Unavailable
from ..integrations.memory import (CATEGORIES, CATEGORY_LABELS, LEDGER_REFUSAL, MemoryRejected, looks_like_ledger_fact,
                                   patient_words)

try:  # S1 owns the registry; fall back to local stand-ins until it is merged
    from .registry import ToolContext, ToolError, register  # type: ignore
except ImportError:  # pragma: no cover - exercised before the S1 merge
    register = None

    @dataclass
    class ToolContext:  # type: ignore[no-redef]
        patient: str
        request_id: str | None = None
        reason: str | None = None

    class ToolError(Exception):  # type: ignore[no-redef]
        def __init__(self, code: str, message: str, retry: bool = False):
            super().__init__(message)
            self.code, self.message, self.retry = code, message, retry

UNAVAILABLE_MSG = "现在取不到他的记忆，请稍后再试。"
XIAOYIN = {"type": "xiaoyin", "id": "xiaoyin"}


def _adapter():
    return base.get_memory()


def _who(patient: str) -> str:
    return "周叔" if patient == "P000043" else patient


def _preview(text: str, n: int = 24) -> str:
    return text if len(text) <= n else text[:n]


def _publish(kind: str, patient: str, data: dict, text: str) -> None:
    bus.publish({"kind": kind, "source": "app", "actor": dict(XIAOYIN), "target": {"type": "patient", "id": patient},
                 "data": data, "text": text})
    _invalidate(patient)


def _unavailable() -> ToolError:
    return ToolError("unavailable", UNAVAILABLE_MSG, retry=True)


def _rejected(e: MemoryRejected) -> ToolError:
    if e.code == "not_found" or e.status == 404:
        return ToolError("not_found", "没有找到这条记忆。它可能还没写好，过一会儿再试。")
    if e.code in ("memory_content_refused",):
        return ToolError("invalid_argument", "这句话不能记（可能含身份证号、银行卡号之类的隐私信息），不要重试。")
    if e.code == "memory_conflict":
        return ToolError("invalid_argument", "同一条编号下内容变了，请换一个新的 request_id。")
    return ToolError("invalid_argument", "这次没有记成，请换个说法再试。")


def _lines_flat(groups: dict) -> list[dict]:
    return [ln for c in CATEGORIES for ln in groups.get(c, [])]


def _out_line(ln: dict) -> dict:
    return {"line_id": ln["line_id"], "text": ln["text"], "category": ln["category"],
            "date": (ln.get("source") or {}).get("date") or (ln.get("created_at") or "")[:10] or None,
            "original": (ln.get("source") or {}).get("text")}


# --------------------------------------------------------------------------- handlers

async def mem_open(ctx: ToolContext, args: dict) -> dict:
    try:
        data = await _adapter().open_context(ctx.patient)
    except Unavailable:
        raise _unavailable() from None
    out = {"address_as": data.get("address_as"), "about": data.get("about", []), "habits": data.get("habits", []),
           "doing": data.get("doing", []), "text": data.get("text", "")}
    res = {"data": out, "as_of": clock.iso()}
    if not (out["about"] or out["habits"] or out["doing"]):
        res["say"] = "还没有记下关于他的事，可以在聊天里慢慢了解。"
    return res


async def mem_remember(ctx: ToolContext, args: dict) -> dict:
    text = str(args.get("text") or "").strip()
    source_text = str(args.get("source_text") or "").strip() or None
    category = args.get("category")
    if not text:
        raise ToolError("invalid_argument", "要记的内容不能为空。")
    if category is not None and category not in CATEGORIES:
        raise ToolError("invalid_argument", "category 只能是 about、habit、doing。")
    if looks_like_ledger_fact(text) or (source_text and looks_like_ledger_fact(source_text)):
        return {"data": {"status": "not_remembered", "reason": "ledger_fact", "use_tool": "ledger_add"},
                "say": LEDGER_REFUSAL, "as_of": clock.iso()}
    try:
        r = await _adapter().remember(ctx.patient, text, category, source_text, request_id=ctx.request_id)
    except Unavailable:
        raise _unavailable() from None
    except MemoryRejected as e:
        raise _rejected(e) from None
    _publish("xiaoyin.memory_add", ctx.patient,
             {"line_id": r["line_id"], "category": r["category"], "text_preview": _preview(text)},
             f"小茵记住了{_who(ctx.patient)}的一件事")
    return {"data": {"status": "remembered", "line_id": r["line_id"], "category": r["category"],
                     "pending": bool(r.get("pending", True))},
            "say": "已经记下，过一会儿会出现在“我的记忆”里。", "as_of": clock.iso()}


async def mem_recall(ctx: ToolContext, args: dict) -> dict:
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolError("invalid_argument", "要找什么，请给出 query。")
    limit = int(args.get("limit") or 8)
    try:
        items = await _adapter().recall(ctx.patient, query, max(1, min(limit, 20)))
    except Unavailable:
        raise _unavailable() from None
    except MemoryRejected as e:
        raise _rejected(e) from None
    res = {"data": {"items": items, "count": len(items)}, "as_of": clock.iso()}
    if not items:
        res["say"] = "没有找到相关的记忆。"
    return res


async def mem_forget(ctx: ToolContext, args: dict) -> dict:
    line_id = args.get("line_id") or None
    text = str(args.get("text") or "").strip() or None
    if not line_id and not text:
        raise ToolError("invalid_argument", "请给出 line_id，或者用原话描述要忘掉哪条。")
    try:
        r = await _adapter().forget(ctx.patient, line_id, text)
    except Unavailable:
        raise _unavailable() from None
    except MemoryRejected as e:
        raise _rejected(e) from None
    if not r.get("already"):
        _publish("xiaoyin.memory_forget", ctx.patient, {"line_id": r.get("line_id")},
                 f"小茵忘掉了{_who(ctx.patient)}的一条记忆")
    return {"data": {"status": "forgotten", "line_id": r.get("line_id"), "restorable": bool(r.get("restorable", True))},
            "say": "已经忘掉，需要的话可以在“我的记忆”里恢复。" if r.get("restorable", True) else "已经忘掉。",
            "as_of": clock.iso()}


async def mem_list(ctx: ToolContext, args: dict) -> dict:
    try:
        data = await _adapter().list(ctx.patient)
    except Unavailable:
        raise _unavailable() from None
    groups = {c: [_out_line(ln) for ln in data["groups"].get(c, [])] for c in CATEGORIES}
    total = sum(len(v) for v in groups.values())
    res = {"data": {"groups": groups, "labels": dict(CATEGORY_LABELS), "total": total}, "as_of": clock.iso()}
    if not total:
        res["say"] = "目前还没有记下什么。"
    return res


HANDLERS = {"mem_open": mem_open, "mem_remember": mem_remember, "mem_recall": mem_recall,
            "mem_forget": mem_forget, "mem_list": mem_list}


def register_all(reg=None) -> None:
    """Register the five handlers with S1's registry (called at import when it exists)."""
    reg = reg or register
    if reg is None:
        raise RuntimeError("superline.tools.registry is not available yet")
    for name, fn in HANDLERS.items():
        reg(name, fn)


if register is not None:
    register_all()


# --------------------------------------------------------------------------- in-process API

_CACHE: dict[str, tuple[float, dict]] = {}
CACHE_TTL_S = 15.0


def _invalidate(patient: str) -> None:
    _CACHE.pop(patient, None)


async def _list_cached(patient: str) -> dict:
    hit = _CACHE.get(patient)
    if hit and time.monotonic() - hit[0] < CACHE_TTL_S:
        return hit[1]
    data = await _adapter().list(patient)
    _CACHE[patient] = (time.monotonic(), data)
    return data


async def submit_turn_for(patient: str, turn: list[dict]) -> dict:
    """Forward one finished turn: only the patient's own words go to memory.
    Returns {accepted, job_id?, state?, kept, dropped}. Raises Unavailable when the platform is down."""
    words = patient_words(turn)
    dropped = sum(1 for m in turn or [] if m.get("role") == "user") - len(words)
    if not words:
        return {"accepted": False, "reason": "no_patient_words", "kept": 0, "dropped": max(dropped, 0)}
    r = await _adapter().submit_turn(patient, turn)
    _invalidate(patient)
    return {**r, "kept": len(words), "dropped": max(dropped, 0)}


async def memory_view(patient: str) -> dict:
    """What 我的记忆 shows: groups about/habit/doing, each line
    {line_id, text, category, date, original, status: active|forgotten, restorable}."""
    data = await _list_cached(patient)
    groups: dict[str, list[dict]] = {}
    for c in CATEGORIES:
        lines = []
        for ln in data["groups"].get(c, []):
            o = _out_line(ln)
            o.update(status="active", restorable=False)
            lines.append(o)
        for ln in data.get("forgotten", []):
            if ln["category"] == c:
                o = _out_line(ln)
                o.update(status="forgotten", restorable=bool(ln.get("restorable", True)))
                lines.append(o)
        groups[c] = lines
    return {"groups": groups, "labels": dict(CATEGORY_LABELS),
            "total": sum(1 for g in groups.values() for ln in g if ln["status"] == "active"),
            "server_time": clock.iso(), "today": str(clock.today())}


async def orbit_view(patient: str) -> dict:
    """Star-map view: active lines with category and created_at only (no text)."""
    data = await _list_cached(patient)
    lines = [{"line_id": ln["line_id"], "category": ln["category"], "created_at": ln.get("created_at")}
             for ln in _lines_flat(data["groups"])]
    counts = {c: sum(1 for x in lines if x["category"] == c) for c in CATEGORIES}
    return {"patient": patient, "lines": lines, "counts": counts, "server_time": clock.iso()}


async def forget_line(patient: str, line_id: str) -> dict:
    """Page action: forget one line (publishes the event)."""
    r = await _adapter().forget(patient, line_id, None)
    if not r.get("already"):
        _publish("xiaoyin.memory_forget", patient, {"line_id": r.get("line_id")}, f"{_who(patient)}忘掉了一条记忆")
    _invalidate(patient)
    return r


async def restore_line(patient: str, line_id: str) -> dict:
    """Page action: restore a forgotten line."""
    r = await _adapter().restore(patient, line_id)
    _invalidate(patient)
    return r
