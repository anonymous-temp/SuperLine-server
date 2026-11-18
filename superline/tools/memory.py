"""C1 tool handlers: mem_open, mem_remember, mem_recall, mem_forget, mem_list (docs/contracts/04-tools.md).

Also the in-process functions other packages call:
  `await submit_turn_for(patient, turn)`   POST /app/v1/turns (S1)
  `await memory_view(patient)`             我的记忆 page and operator memory API (S4)
  `await orbit_view(patient)`              star-map orbit view (V2)
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from time import monotonic

from .. import bus, clock
from ..integrations import base
from ..integrations.base import Unavailable
from ..integrations.memory import (CATEGORIES, CATEGORY_LABELS, LEDGER_REFUSAL, MemoryRejected, looks_like_ledger_fact,
                                   patient_messages)

from .registry import ToolContext, ToolError

UNAVAILABLE_MSG = "现在取不到他的记忆，请稍后再试。"
XIAOYIN = {"type": "xiaoyin", "id": "xiaoyin"}
import logging

log = logging.getLogger("superline.tools.memory")
PLATFORM_TIMEOUT = 4.0
WRITE_TIMEOUT = 20.0          # writes may take longer on the platform; they are idempotent by request id
SAVE_RETRY_EVERY = 15.0
SAVE_RETRY_ATTEMPTS = 8


class PlatformTimeout(Unavailable):
    """The platform did not answer in time; a write may still complete there."""


def _adapter():
    return base.get_memory()


def _who(patient: str) -> str:
    return "周叔" if patient == "P000043" else patient


def _preview(text: str, n: int = 24) -> str:
    return text if len(text) <= n else text[:n]


def _publish(kind: str, patient: str, data: dict, text: str) -> None:
    bus.publish({"kind": kind, "source": "app", "actor": dict(XIAOYIN), "target": {"type": "patient", "id": patient},
                 "data": data, "text": text})


async def _platform(operation, timeout: float | None = None):
    try:
        async with asyncio.timeout(PLATFORM_TIMEOUT if timeout is None else timeout):
            return await operation
    except TimeoutError:
        raise PlatformTimeout("memory request timed out") from None


_saving: dict[str, asyncio.Task] = {}


def _write_timeout() -> float:
    return WRITE_TIMEOUT


def _finish_save_later(patient: str, text: str, category: str | None, source_text: str | None, request_id: str) -> None:
    """A remember call timed out. The platform's /remember is idempotent per request id, so re-send the same call
    in the background until it returns a receipt, then publish the memory event (the star appears late, not never)."""
    key = f"{patient}:{request_id}"
    if key in _saving and not _saving[key].done():
        return

    async def run():
        for _ in range(SAVE_RETRY_ATTEMPTS):
            await asyncio.sleep(SAVE_RETRY_EVERY)
            try:
                r = await _platform(_adapter().remember(patient, text, category, source_text, request_id=request_id),
                                    _write_timeout())
            except (Unavailable, MemoryRejected):
                continue
            _invalidate(patient)
            _publish("xiaoyin.memory_add", patient,
                     {"line_id": r["line_id"], "category": r["category"], "text_preview": _preview(text)},
                     f"小茵记住了{_who(patient)}的一件事")
            return
        log.warning("memory save still unconfirmed after retries")

    try:
        _saving[key] = asyncio.get_running_loop().create_task(run())
    except RuntimeError:
        pass


def _unavailable() -> ToolError:
    return ToolError("unavailable", UNAVAILABLE_MSG, retry=True)


def _rejected(e: MemoryRejected) -> ToolError:
    if e.code == "not_found" or e.status == 404:
        return ToolError("not_found", "没有找到这条记忆。它可能还没写好，过一会儿再试。")
    if e.code in ("memory_content_refused",):
        return ToolError("invalid_argument", "这句话不能记（可能含身份证号、银行卡号之类的隐私信息），不要重试。")
    if e.code == "memory_conflict":
        return ToolError("invalid_argument", "这条记忆的内容已变更，请刷新后再试。")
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
        data, as_of = await open_context(ctx.patient)
    except Unavailable:
        raise _unavailable() from None
    except MemoryRejected as e:
        raise _rejected(e) from None
    out = {"address_as": data.get("address_as"), "about": data.get("about", []), "habits": data.get("habits", []),
           "doing": data.get("doing", []), "text": data.get("text", "")}
    res = {"data": out, "as_of": as_of}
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
    try:
        r = await remember_line(ctx.patient, text, category, source_text, request_id=ctx.request_id)
    except ToolError as exc:
        if exc.error.get("reason") != "ledger_fact":
            raise
        return {"data": {"status": "not_remembered", "reason": "ledger_fact", "use_tool": "ledger_add"},
                "say": LEDGER_REFUSAL, "as_of": clock.iso()}
    if r.get("saving"):
        return {"data": {"status": "saving", "category": r["category"], "pending": True},
                "say": "正在记，记忆服务有点慢，一会儿会出现在“我的记忆”里；不用再说一遍。", "as_of": clock.iso()}
    return {"data": {"status": "remembered", "line_id": r["line_id"], "category": r["category"],
                     "pending": bool(r.get("pending", True))},
            "say": "已经记下，过一会儿会出现在“我的记忆”里。", "as_of": clock.iso()}


async def mem_recall(ctx: ToolContext, args: dict) -> dict:
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolError("invalid_argument", "要找什么，请给出 query。")
    limit = int(args.get("limit") or 8)
    try:
        items = await _platform(_adapter().recall(ctx.patient, query, max(1, min(limit, 20))))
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
    r = await forget_line(ctx.patient, line_id, text)
    return {"data": {"status": "forgotten", "line_id": r.get("line_id"), "restorable": bool(r.get("restorable", True))},
            "say": "已经忘掉，需要的话可以在“我的记忆”里恢复。" if r.get("restorable", True) else "已经忘掉。",
            "as_of": clock.iso()}


async def mem_list(ctx: ToolContext, args: dict) -> dict:
    try:
        data = await _platform(_adapter().list(ctx.patient))
    except Unavailable:
        raise _unavailable() from None
    except MemoryRejected as e:
        raise _rejected(e) from None
    groups = {c: [_out_line(ln) for ln in data["groups"].get(c, [])] for c in CATEGORIES}
    total = sum(len(v) for v in groups.values())
    res = {"data": {"groups": groups, "labels": dict(CATEGORY_LABELS), "total": total}, "as_of": clock.iso()}
    if not total:
        res["say"] = "目前还没有记下什么。"
    return res


HANDLERS = {"mem_open": mem_open, "mem_remember": mem_remember, "mem_recall": mem_recall,
            "mem_forget": mem_forget, "mem_list": mem_list}


# --------------------------------------------------------------------------- in-process API

_CACHE: dict[str, tuple[float, dict]] = {}
CACHE_TTL_S = 15.0
CONTEXT_TTL_S = 120.0
CONTEXT_MAX_AGE_S = 300.0
CONTEXT_CACHE_LIMIT = 1024
_contexts: OrderedDict[str, tuple[base.MemoryAdapter, float, dict, str]] = OrderedDict()
_refreshes: dict[str, tuple[base.MemoryAdapter, asyncio.Task]] = {}
_context_tasks: set[asyncio.Task] = set()


def _invalidate(patient: str) -> None:
    _CACHE.pop(patient, None)
    _contexts.pop(patient, None)
    _refreshes.pop(patient, None)


async def _refresh_context(adapter, patient):
    data = await _platform(adapter.open_context(patient))
    stamp = clock.iso()
    pending = _refreshes.get(patient)
    if pending and pending[1] is asyncio.current_task():
        _contexts[patient] = (adapter, monotonic(), data, stamp)
        _contexts.move_to_end(patient)
        if len(_contexts) > CONTEXT_CACHE_LIMIT:
            _contexts.popitem(last=False)
    return data, stamp


def _finish_refresh(patient, task):
    if _refreshes.get(patient, (None, None))[1] is task:
        _refreshes.pop(patient, None)
    _context_tasks.discard(task)
    if not task.cancelled():
        task.exception()


async def open_context(patient):
    """Return the patient's opening context and its simulated fetch time."""
    adapter = _adapter()
    hit = _contexts.get(patient)
    if hit and hit[0] is adapter:
        age = monotonic() - hit[1]
        _contexts.move_to_end(patient)
        if age < CONTEXT_TTL_S:
            return hit[2], hit[3]
    else:
        hit = None
    pending = _refreshes.get(patient)
    if pending and pending[0] is adapter:
        task = pending[1]
    else:
        task = asyncio.create_task(_refresh_context(adapter, patient))
        _refreshes[patient] = (adapter, task)
        _context_tasks.add(task)
        task.add_done_callback(lambda done: _finish_refresh(patient, done))
    if hit and age < CONTEXT_MAX_AGE_S:
        return hit[2], hit[3]
    return await asyncio.shield(task)


async def close_context_cache():
    tasks = list(_context_tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    _contexts.clear()


async def _list_cached(patient: str) -> dict:
    hit = _CACHE.get(patient)
    if hit and monotonic() - hit[0] < CACHE_TTL_S:
        return hit[1]
    data = await _platform(_adapter().list(patient))
    _CACHE[patient] = (monotonic(), data)
    return data


async def submit_turn_for(patient: str, turn: list[dict]) -> dict:
    """Forward one finished turn: only the patient's own words go to memory.
    Returns {accepted, job_id?, state?, kept, dropped}. Raises Unavailable when the platform is down."""
    messages = patient_messages(turn)
    dropped = sum(1 for m in turn or [] if m.get("role") == "user") - len(messages)
    if not messages:
        return {"accepted": False, "reason": "no_patient_words", "kept": 0, "dropped": max(dropped, 0)}
    try:
        r = await _platform(_adapter().submit_turn(patient, messages))
    except MemoryRejected as exc:
        raise _rejected(exc) from None
    _CACHE.pop(patient, None)
    return {**r, "kept": len(messages), "dropped": max(dropped, 0)}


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


def check_remember_text(text: str, source_text: str | None) -> None:
    if looks_like_ledger_fact(text) or (source_text and looks_like_ledger_fact(source_text)):
        raise ToolError("invalid_argument", "这是病程数据，请记到账本。", reason="ledger_fact")


async def remember_line(patient: str, text: str, category: str | None, source_text: str | None,
                        *, request_id: str | None = None) -> dict:
    check_remember_text(text, source_text)
    try:
        r = await _platform(_adapter().remember(patient, text, category, source_text, request_id=request_id),
                            _write_timeout())
    except PlatformTimeout:
        _invalidate(patient)
        if request_id:
            _finish_save_later(patient, text, category, source_text, request_id)
            return {"line_id": f"mem:pending-{request_id}", "category": category or "about", "pending": True,
                    "saving": True}
        raise _unavailable() from None
    except Unavailable:
        raise _unavailable() from None
    except MemoryRejected as exc:
        raise _rejected(exc) from None
    finally:
        _invalidate(patient)
    _publish("xiaoyin.memory_add", patient,
             {"line_id": r["line_id"], "category": r["category"], "text_preview": _preview(text)},
             f"小茵记住了{_who(patient)}的一件事")
    return r


async def forget_line(patient: str, line_id: str | None, text: str | None = None) -> dict:
    """Forget a line and publish its event."""
    try:
        r = await _platform(_adapter().forget(patient, line_id, text), _write_timeout())
    except Unavailable:
        raise _unavailable() from None
    except MemoryRejected as exc:
        raise _rejected(exc) from None
    finally:
        _invalidate(patient)
    if not r.get("already"):
        _publish("xiaoyin.memory_forget", patient, {"line_id": r.get("line_id")}, f"小茵忘掉了{_who(patient)}的一条记忆")
    return r


async def restore_line(patient: str, line_id: str) -> dict:
    """Page action: restore a forgotten line."""
    try:
        return await _platform(_adapter().restore(patient, line_id), _write_timeout())
    except Unavailable:
        raise _unavailable() from None
    except MemoryRejected as exc:
        raise _rejected(exc) from None
    finally:
        _invalidate(patient)
