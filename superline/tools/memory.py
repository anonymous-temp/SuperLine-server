"""C1 tool handlers: mem_open, mem_remember, mem_recall, mem_forget, mem_list (docs/contracts/04-tools.md).

Also the in-process functions other packages call:
  `await submit_turn_for(patient, turn, request_id=...)`   durable turn worker
  `await patient_snapshot(patient)`        我的记忆 page (S4)
  `await memory_view(patient)`             operator memory API
  `await orbit_view(patient)`              star-map orbit view (V2)
"""
from __future__ import annotations

import asyncio
import logging
import unicodedata
from collections import OrderedDict
from contextlib import asynccontextmanager
from hashlib import sha256
from time import monotonic, time
from weakref import WeakValueDictionary

from .. import bus, clock, config, db, profile
from ..integrations import base
from ..integrations.base import Unavailable
from ..integrations.memory import (CATEGORIES, CATEGORY_LABELS, MemoryRejected, PlatformAdapter, clear_sources,
                                   LINE_PREFIX, PENDING_PREFIX, RememberUnconfirmed, default_category,
                                   opening_from_groups, memory_sentences,
                                   patient_messages, readback_timeout, remember_message_id)

from ..appapi import inbox
from . import memory_items, memory_mirror as mirror
from .registry import ToolContext, ToolError

UNAVAILABLE_MSG = "记的东西暂时打不开，等会儿再试。"
MIRROR_ERROR = "这页没打开"
XIAOYIN = {"type": "xiaoyin", "id": "xiaoyin"}
log = logging.getLogger("superline.tools.memory")
PLATFORM_TIMEOUT = 4.0
WRITE_TIMEOUT = 20.0          # Platform writes can take longer than reads.
REMEMBER_ACK_TIMEOUT = 2.5
REMEMBER_WRITE_TIMEOUT = 35.0
SAVE_RETRY_EVERY = 15.0
SAVE_RETRY_ATTEMPTS = 8
MIRROR_TIMEOUT = readback_timeout()
MIRROR_TTL = 60.0
PENDING_TTL = 5.0
RESET_TIMEOUT = 35.0


class PlatformTimeout(Unavailable):
    """The platform did not answer in time; a write may still complete there."""


def _adapter():
    return base.get_memory()


def _who(patient: str) -> str:
    from ..profile import address_as

    return address_as(patient) or patient


def _said(text: str, n: int = 40) -> str:
    return text.strip().rstrip("。.！!") if len(text.strip()) <= n else text.strip()[:n] + "…"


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


_saving: dict[tuple[str, str, int], asyncio.Task] = {}
_remembering: dict[tuple[asyncio.AbstractEventLoop, str, str, str | None], asyncio.Task] = {}
_confirming: dict[tuple[asyncio.AbstractEventLoop, str, str], asyncio.Task] = {}
_pulling: dict[tuple[asyncio.AbstractEventLoop, str, str], asyncio.Task] = {}
_deleting: dict[str, asyncio.Task] = {}
_write_locks = WeakValueDictionary()


def _read_epoch(patient):
    row = mirror.state(patient)
    if mirror.blocked(row):
        raise Unavailable("memory reset in progress or failed")
    return row["reset_epoch"]


def _write_lock(patient):
    return _write_locks.setdefault(patient, asyncio.Lock())


@asynccontextmanager
async def _mutation(patient):
    epoch = _read_epoch(patient)
    async with _write_lock(patient):
        if _read_epoch(patient) != epoch:
            raise Unavailable("memory reset since write was requested")
        yield epoch


def _task(tasks, key, run, *, returned_to_caller=False):
    previous = tasks.get(key)
    if previous and not previous.done():
        return previous
    task = tasks[key] = asyncio.create_task(run())

    def completed(done):
        if tasks.get(key) is done:
            tasks.pop(key)
        if not done.cancelled() and (error := done.exception()) is not None and not returned_to_caller:
            log.error("memory background task failed", exc_info=error)

    task.add_done_callback(completed)
    return task


def _record_remember(patient, result, text, source_text, said_at, *, old_id=None):
    line = result.get("_line") or {
        "line_id": result["line_id"], "category": result["category"], "text": result.get("text") or text,
        "created_at": said_at, "source": {"date": said_at[:10], "text": (source_text or text).strip()},
        "message_id": result.get("message_id"), "pending": result["line_id"].startswith("mem:pending-"),
        "saving": bool(result.get("saving")),
    }
    line = {**line, "remember_key": _remember_key(text)}
    mirror.change(patient, line=line, old_id=old_id)
    _invalidate(patient)
    if not result.get("saving"):
        _publish("xiaoyin.memory_add", patient,
                 {"line_id": result["line_id"], "category": result["category"], "text_preview": _preview(text)},
                 f"SuperLine 记住了{_who(patient)}的一件事")


UNSAVED_REFUSED = "刚才那条没记上：系统觉得它像敏感号码。要换个说法再记吗？"
UNSAVED_UNAVAILABLE = "刚才那条没记上，记忆这会儿连不上。过一会儿再说一遍就行。"
UNSAVED_OTHER = "刚才那条没记上。要换个说法再记一次吗？"


def _unsaved_notice(reason) -> str:
    """What the patient is told when a write already acknowledged with "正在记" is not kept by the platform."""
    code = getattr(reason, "code", None)
    if code == "memory_content_refused" or (isinstance(reason, ToolError) and reason.error.get("reason") == "memory_content_refused"):
        return UNSAVED_REFUSED
    if isinstance(reason, (Unavailable, TimeoutError)) or code == "unavailable":
        return UNSAVED_UNAVAILABLE
    return UNSAVED_OTHER


def _notify_unsaved(patient, reason) -> None:
    """Say in the conversation that an acknowledged write was dropped; the saving line is already off the page."""
    try:
        inbox.post(patient, "task_receipt", _unsaved_notice(reason), "")
    except Exception:
        log.exception("could not tell the patient that a memory was not saved")


def _finish_save_later(patient, text, category, source_text, request_id, said_at, provisional, epoch):
    """Retry with the same source key and timestamp used by the original write."""
    key = (patient, request_id, epoch)
    if key in _saving:
        return

    async def run():
        for _ in range(SAVE_RETRY_ATTEMPTS):
            await asyncio.sleep(SAVE_RETRY_EVERY)
            try:
                async with _mutation(patient) as current:
                    if current != epoch:
                        return
                    r = await _platform(_adapter().remember(patient, text, category, source_text,
                                                            request_id=request_id, said_at=said_at), REMEMBER_WRITE_TIMEOUT)
                    if not mirror.blocked(mirror.state(patient)):
                        _record_remember(patient, r, text, source_text, said_at, old_id=provisional)
                        _confirm_later(patient)
                    return
            except Unavailable:
                row = mirror.state(patient)
                if mirror.blocked(row) or row["reset_epoch"] != epoch:
                    return
                continue
            except MemoryRejected as exc:
                failure = exc
                break
        else:
            failure = Unavailable("memory save still unconfirmed after retries")
        if mirror.state(patient)["reset_epoch"] == epoch:
            mirror.change(patient, old_id=provisional)
            _notify_unsaved(patient, failure)
        log.warning("memory save still unconfirmed after retries")

    _task(_saving, key, run)


def _pull_task(patient, row, *, force=False, poll=None):
    if mirror.blocked(row):
        return None
    key = (asyncio.get_running_loop(), str(config.CONFIG.db_path), patient)
    pending = _pulling.get(key)
    if pending and not pending.done():
        return pending
    if poll == "1" or (poll == "pending" and not any(line.get("pending") for line in mirror.active(row["snapshot"]))):
        return None
    checked_at = row["checked_at"]
    ttl = PENDING_TTL if poll == "pending" and not row["sync_error"] else MIRROR_TTL
    if not force and checked_at is not None and 0 <= time() - checked_at < ttl:
        return None

    async def pull():
        try:
            result = await _platform(_adapter().list(patient), MIRROR_TIMEOUT)
        except (Unavailable, MemoryRejected) as exc:
            log.info("memory mirror pull failed for %s: %s", patient, exc)
            result = None
        except Exception:
            log.exception("memory mirror could not read the platform list")
            result = None
        mirror.finish_pull(patient, row["revision"], result, reset_epoch=row["reset_epoch"])

    return _task(_pulling, key, pull)


def refresh_memory(patient, *, force=False):
    return _pull_task(patient, mirror.state(patient), force=force) is not None


def _confirm_later(patient):
    """Reconcile an acknowledged write with its platform record even if the page stays closed."""
    async def confirm():
        for attempt in range(SAVE_RETRY_ATTEMPTS):
            if attempt:
                await asyncio.sleep(PENDING_TTL)
            row = mirror.state(patient)
            pending = any(line.get("pending") and not line.get("saving") for line in mirror.active(row["snapshot"]))
            if mirror.blocked(row) or not pending:
                return
            if task := _pull_task(patient, row, force=True):
                await asyncio.shield(task)

    _task(_confirming, (asyncio.get_running_loop(), str(config.CONFIG.db_path), patient), confirm)


async def patient_snapshot(patient, *, poll=None):
    row = mirror.state(patient)
    task = _pull_task(patient, row, force=poll is None, poll=poll)
    syncing = task is not None and not task.done()
    snapshot = row["snapshot"]
    data = {"groups": {category: snapshot.get("groups", {}).get(category, []) for category in CATEGORIES},
            "forgotten": snapshot.get("forgotten", []), "syncing": syncing, "synced_at": row["synced_at"]}
    if row["reset_status"] == "pending":
        data["syncing"] = True
    elif not syncing and (row["sync_error"] or mirror.blocked(row)):
        data["error"] = {"code": "unavailable", "message": MIRROR_ERROR, "retry": True}
    return data


async def _tool_snapshot(patient, *, cold_wait=None):
    row = mirror.state(patient)
    active = memory_items.project(patient, row["snapshot"])
    task = _pull_task(patient, row)
    if not active and task:
        try:
            await asyncio.wait_for(asyncio.shield(task), PLATFORM_TIMEOUT if cold_wait is None else cold_wait)
        except TimeoutError:
            # A concurrent write can populate the mirror while the pull is pending.
            pass
        row = mirror.state(patient)
        active = memory_items.project(patient, row["snapshot"])
    syncing = task is not None and not task.done()
    if mirror.blocked(row):
        raise _unavailable()
    dates = [line["created_at"] for line in active if line.get("created_at")]
    if row["synced_at"]:
        dates.append(row["synced_at"])
    degraded = not syncing and bool(row["sync_error"])
    cloud_checked = not (syncing or degraded) and row["synced_at"] is not None and row["checked_at"] is not None
    return row["snapshot"], active, syncing, max(dates, default=clock.real.iso()), degraded, cloud_checked


def _memory_receipt(data, as_of, *, cloud_checked, degraded, found):
    data["source"] = "cloud_verified" if cloud_checked else "local"
    receipt = {"data": data, "as_of": as_of}
    if not found:
        receipt["say"] = "我没记过这件事。" if cloud_checked else "我这会儿没找到。"
    if degraded:
        receipt["warnings"] = [MIRROR_ERROR]
    return receipt


def local_habits(patient):
    """Read the mirror and a recent cached opening without waiting for the platform."""
    row = mirror.state(patient)
    if mirror.blocked(row):
        return []
    habits = [line["text"] for line in memory_items.groups(patient, row["snapshot"]).get("habit", [])]
    hit = _contexts.get(patient)
    if not row["snapshot"] and hit and hit[0] is _adapter() and monotonic() - hit[1] < CONTEXT_MAX_AGE_S:
        habits = hit[2].get("habits", [])
    _pull_task(patient, row)
    return habits


def begin_reset(conn, patient):
    from . import turn_queue

    mirror.begin_reset(conn, patient)
    clear_sources(conn, patient)
    memory_items.clear(conn, patient)
    turn_queue.clear(conn, patient)


def reset_status(patient):
    row = mirror.state(patient)
    return row["reset_status"], row["reset_error"]


def start_reset(patient):
    if reset_status(patient)[0] != "pending":
        return
    _invalidate(patient)

    async def delete():
        # Wait for any write that was already sent, so it cannot recreate the subject after deletion.
        async with _write_lock(patient):
            with db.tx() as conn:
                clear_sources(conn, patient)
            error = None
            try:
                await _platform(_adapter().delete_subject(patient), RESET_TIMEOUT)
            except PlatformTimeout:
                error = "平台请求超时"
            except (Unavailable, MemoryRejected) as exc:
                error = str(exc) or "平台记忆服务暂时不可用"
            except Exception:
                log.exception("memory subject reset failed")
                error = "服务端暂时无法完成清除"
            mirror.finish_reset(patient, error)

    return _task(_deleting, patient, delete)


async def drain_patient_tasks(patient):
    """Join queued writes and reads before the final account purge."""
    tasks = [task for key, task in _saving.items() if key[0] == patient]
    for registry in (_remembering, _confirming, _pulling):
        tasks.extend(task for key, task in registry.items() if key[1] == patient)
    if refresh := _refreshes.get(patient):
        tasks.append(refresh[1])
    await asyncio.gather(*tasks, return_exceptions=True)
    _invalidate(patient)


def retry_reset(patient):
    if reset_status(patient)[0] == "failed":
        with db.tx() as conn:
            begin_reset(conn, patient)
    start_reset(patient)


async def warm_memory():
    from .. import auth, population

    # Cache the roster on the SQLite connection's owning thread before peers warm it in a worker.
    population.detail_patient_ids()
    # An existing device can have cloud memories before the first local mirror row exists.
    for patient in sorted(set(mirror.patients()) | set(auth.device_patients())):
        if reset_status(patient)[0] == "pending":
            start_reset(patient)
        else:
            refresh_memory(patient, force=True)


def _unavailable() -> ToolError:
    return ToolError("unavailable", UNAVAILABLE_MSG, retry=True)


def _rejected(e: MemoryRejected) -> ToolError:
    if e.code == "not_found" or e.status == 404:
        return ToolError("not_found", "没找到这条，可能还没记好，过会儿再看。")
    if e.code in ("memory_content_refused",):
        return ToolError("invalid_argument", "这句话里像有身份证号、银行卡号这类信息，不能记。", reason=e.code)
    if e.code == "memory_conflict":
        return ToolError("invalid_argument", "这条刚被改过，刷新一下再改。")
    return ToolError("invalid_argument", "这次没记上，换个说法试试。")


def _lines_flat(groups: dict) -> list[dict]:
    return [ln for c in CATEGORIES for ln in groups.get(c, [])]


def _out_line(ln: dict, withheld=frozenset()) -> dict:
    said = (ln.get("source") or {}).get("text")
    return {"line_id": ln["line_id"], "text": ln["text"], "category": ln["category"],
            "date": (ln.get("source") or {}).get("date") or (ln.get("created_at") or "")[:10] or None,
            "original": None if said and _squash(said) in withheld else said}


def _withheld_sources(patient, snapshot) -> frozenset:
    """Sentences that also yielded a line the person has since had forgotten. Such a sentence is no longer told with
    the other lines it yielded: it would bring the forgotten thing back in the person's own words (seen 2026-12-04:
    the name line still carried 「…我对头孢过敏」 after the allergy had been forgotten)."""
    gone = snapshot.get("forgotten", []) + [line for line in memory_items.project(patient, snapshot, hidden=True)
                                            if line.get("forgotten")]
    return frozenset(_squash(text) for text in ((line.get("source") or {}).get("text") for line in gone) if text)


# --------------------------------------------------------------------------- handlers

async def mem_open(ctx: ToolContext, args: dict) -> dict:
    snapshot, lines, syncing, as_of, degraded, cloud_checked = await _tool_snapshot(ctx.patient)
    out = {**opening_from_groups(memory_items.groups(ctx.patient, snapshot), profile.address_as(ctx.patient)),
           "syncing": syncing}
    cloud_checked = cloud_checked and not any(line.get("pending") for line in lines)
    return _memory_receipt(out, as_of, cloud_checked=cloud_checked, degraded=degraded, found=bool(lines))


async def mem_remember(ctx: ToolContext, args: dict) -> dict:
    if not memory_items.enabled(ctx.patient):
        return {"data": {"status": "disabled", "save_stage": "not_remembered"},
                "say": "你关了记忆，在‘我的记忆’底下能打开。"}
    text = str(args.get("text") or "").strip()
    source_text = str(args.get("source_text") or "").strip() or None
    category = args.get("category")
    if not text:
        raise ToolError("invalid_argument", "要记的内容不能为空。")
    if category is not None and category not in CATEGORIES:
        raise ToolError("invalid_argument", "category 只能是 about、habit、doing。")
    # How the person wants to be addressed is the model's reading of what he said; it becomes his profile record.
    address = args.get("address_as")
    if isinstance(address, str) and address.strip():
        try:
            profile.put(ctx.patient, "address_as", address, "memory")
        except profile.ProfileError:
            raise ToolError("invalid_argument", "称呼最多 20 个字。") from None

    def saving():
        return {"data": {"status": "saving", "save_stage": "saving",
                         "category": category or default_category(), "pending": True},
                "say": f"正在记：{_said(text)}。", "as_of": clock.real.iso()}

    acknowledged = False
    show_pending = None

    def on_start(publish_pending):
        nonlocal show_pending
        show_pending = publish_pending
        if acknowledged:
            publish_pending()

    key = (asyncio.get_running_loop(), str(config.CONFIG.db_path), ctx.patient, ctx.request_id)
    task = _task(_remembering, key, lambda: remember_line(
        ctx.patient, text, category, source_text, request_id=ctx.request_id, on_start=on_start),
        returned_to_caller=True)
    try:
        r = await asyncio.wait_for(asyncio.shield(task), REMEMBER_ACK_TIMEOUT)
    except TimeoutError:
        acknowledged = True
        if show_pending and not task.done():
            show_pending()

        def confirm(done):
            if not done.cancelled():
                if done.exception() is None:
                    _confirm_later(ctx.patient)
                else:
                    log.warning("memory write rejected after the saving receipt")
                    _notify_unsaved(ctx.patient, done.exception())

        task.add_done_callback(confirm)
        return saving()
    except ToolError as exc:
        if exc.code == "unavailable":
            raise ToolError("unavailable", exc.message, retry=exc.retry, stage="unavailable") from None
        raise
    if r.get("saving"):
        return saving()
    # A completed platform submission can still lack a readable record.
    readable = next((line["line_id"] for line in mirror.active(mirror.state(ctx.patient)["snapshot"])
                     if not line.get("pending") and not line["line_id"].startswith("mem:pending-")
                     and (line["line_id"] == r["line_id"] or
                          (r.get("message_id") and line.get("message_id") == r["message_id"]))), None)
    already = bool(r.get("already"))
    data = {"status": "remembered", "line_id": r["line_id"], "category": r["category"],
            "pending": bool(r.get("pending", True)), "already": already,
            "save_stage": "platform_readable" if readable else "local_accepted"}
    if readable:
        data["readable_line_id"] = readable
        say = "这句话已记过。" if already else f"记下了：{_said(text)}。"
    else:
        say = "之前记过了。" if already else f"记下了：{_said(text)}。"
    return {"data": data, "say": say, "as_of": clock.real.iso()}


async def mem_recall(ctx: ToolContext, args: dict) -> dict:
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolError("invalid_argument", "你想找哪一件事？")
    limit = max(1, min(int(args.get("limit") or 8), 20))
    epoch = mirror.state(ctx.patient)["reset_epoch"]
    _, active, syncing, as_of, degraded, cloud_checked = await _tool_snapshot(ctx.patient, cold_wait=0.1)
    # The platform selects records. The local projection applies edits and deletions to the selected records.
    found = None
    if not active or (not syncing and not degraded):
        try:
            found = await _platform(_adapter().recall(ctx.patient, query, limit))
        except (Unavailable, MemoryRejected):
            pass
    row = mirror.state(ctx.patient)
    if mirror.blocked(row) or row["reset_epoch"] != epoch:
        raise _unavailable()
    snapshot = row["snapshot"]
    active = memory_items.project(ctx.patient, snapshot)
    withheld = _withheld_sources(ctx.patient, snapshot)
    pending = [_out_line(line, withheld) for line in active if line.get("pending")]
    if found is None:
        items, cloud_checked = [_out_line(line, withheld) for line in active if not line.get("pending")], False
    else:
        projected = {line["line_id"]: [] for line in mirror.active(snapshot) + snapshot.get("forgotten", [])}
        for line in active:
            projected[line["line_id"].partition("~")[0]].append(_out_line(line, withheld))
        items = []
        allow_unknown = not memory_items.has_suppressed(ctx.patient)
        for hit in found:
            if hit["line_id"] in projected:
                items.extend(projected[hit["line_id"]])
            elif allow_unknown:
                items.append({key: hit[key] for key in ("line_id", "text", "category")})
    selected = {item["line_id"] for item in items}
    items.extend(line for line in pending if line["line_id"] not in selected)
    cloud_checked = cloud_checked and not pending
    data = {"items": items, "count": len(items), "syncing": syncing}
    return _memory_receipt(data, as_of, cloud_checked=cloud_checked, degraded=degraded, found=bool(items))


def _squash(text: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKC", text or "").casefold() if ch.isalnum())


async def _mutation_lines(patient):
    _, lines, _, _, _, checked = await _tool_snapshot(patient)
    if not lines and not checked:
        raise _unavailable()
    return lines


def _resolve_lines(lines, line_id: str | None, text: str | None) -> list[dict]:
    """Exact targets only. The model chooses a paraphrased target from the caller's own candidates."""
    if line_id:
        exact = [line for line in lines if line["line_id"] == line_id]
        if exact or not line_id.startswith(LINE_PREFIX + PENDING_PREFIX) or "~" in line_id:
            return exact
        message_id = line_id.removeprefix(LINE_PREFIX + PENDING_PREFIX)
        return [line for line in lines if line.get("message_id") == message_id and "~" not in line["line_id"]]
    wanted = _squash(text or "")
    return [line for line in lines if wanted and _squash(line["text"]) == wanted]


def _choose(lines: list[dict], verb: str) -> dict:
    """No exact match: hand the model every line so it can pick the id, or ask the patient."""
    return {"data": {"status": "choose",
                     "candidates": [{"line_id": line["line_id"], "text": line["text"]} for line in lines]},
            "say": f"你说的是哪一条？告诉我，我就{verb}。", "as_of": clock.real.iso()}


async def mem_forget(ctx: ToolContext, args: dict) -> dict:
    line_id = args.get("line_id") or None
    text = str(args.get("text") or "").strip() or None
    if not line_id and not text:
        raise ToolError("invalid_argument", "你想忘掉哪一件事？")
    target = None
    if text and not line_id:
        lines = await _mutation_lines(ctx.patient)
        found = _resolve_lines(lines, None, text)
        if len(found) == 1:
            target, line_id = found[0], found[0]["line_id"]
        elif lines:
            return _choose(found or lines, "忘掉")
        else:
            raise ToolError("not_found", "我还没记什么。")
    elif line_id:
        lines = memory_items.project(ctx.patient, mirror.state(ctx.patient)["snapshot"])
        matches = _resolve_lines(lines, line_id, None)
        if len(matches) == 1:
            target = matches[0]
            line_id = target["line_id"]
    r = await forget_line(ctx.patient, line_id, text if target is None else None)
    target = target or next((line for line in mirror.state(ctx.patient)["snapshot"].get("forgotten", ())
                             if line["line_id"] == r.get("line_id")), {})
    shown = target.get("text")
    return {"data": {"status": "forgotten", "line_id": r.get("line_id"), "restorable": bool(r.get("restorable", True)),
                     "text": shown, "original": (target.get("source") or {}).get("text")},
            "say": "好，忘掉了。",
            "as_of": clock.real.iso()}


async def mem_update(ctx: ToolContext, args: dict) -> dict:
    """Change one remembered line to a new value in one step: the new line is written before the old one is
    given up for good, and a failed write puts the old line back."""
    line_id = args.get("line_id") or None
    locator = str(args.get("text") or "").strip() or None
    old_value = str(args.get("old_value") or "").strip() or None
    new_value = str(args.get("new_value") or "").strip() or None
    new_text = str(args.get("new_text") or "").strip() or None
    if not line_id and not locator:
        raise ToolError("invalid_argument", "你想改哪一条？")
    if not new_text and not new_value:
        raise ToolError("invalid_argument", "要改成什么？")
    lines = await _mutation_lines(ctx.patient)
    found = _resolve_lines(lines, line_id, None if line_id else locator)
    if len(found) != 1:
        if line_id or not lines:
            raise ToolError("not_found", "没找到你说的这条，我没记过。")
        return _choose(found or lines, "改")
    line = found[0]
    # Exact edits only: the old value replaced where it literally occurs, else the whole new line the model wrote.
    if old_value and new_value and old_value in line["text"]:
        replacement = line["text"].replace(old_value, new_value)
    elif new_text:
        replacement = new_text
    else:
        raise ToolError("invalid_argument", "要改成什么？把改好后的整句给我。")
    if _squash(replacement) == _squash(line["text"]):
        return {"data": {"status": "unchanged", "line_id": line["line_id"], "text": line["text"]},
                "say": "这条本来就是这样。", "as_of": clock.real.iso()}
    source = str(args.get("source_text") or "").strip() or None
    r = await edit_line(ctx.patient, line["line_id"], replacement, None, source)
    new_id = r["remembered"].get("line_id")
    kept = r.get("forgotten") or {}
    _publish("xiaoyin.memory_add", ctx.patient, {"line_id": new_id, "category": line.get("category"),
                                                  "text_preview": _preview(replacement)},
             f"SuperLine 改了{_who(ctx.patient)}的一条记忆")
    return {"data": {"status": "updated", "line_id": new_id, "old_line_id": kept.get("line_id", line["line_id"]),
                     "text": replacement, "old_text": line["text"], "original": (line.get("source") or {}).get("text"),
                     "restorable": True},
            "say": f"改好了：{replacement}。", "as_of": clock.real.iso()}


async def mem_list(ctx: ToolContext, args: dict) -> dict:
    """What is remembered, told from the same record as the opening and the per-turn summary: the platform's list
    folded into the local mirror, which also holds what was saved a moment ago and is not yet written there. When
    the platform does not answer, the mirror alone is told, and the receipt says so."""
    warning = None
    try:
        before = mirror.state(ctx.patient)
        if mirror.blocked(before):
            raise Unavailable("memory reset in progress or failed")
        data = await _platform(_adapter().list(ctx.patient))
        cloud = mirror.finish_pull(ctx.patient, before["revision"], data, reset_epoch=before["reset_epoch"])
        row = mirror.state(ctx.patient)
        if mirror.blocked(row):
            raise Unavailable("memory reset in progress or failed")
    except Unavailable:
        cloud = False
        warning = MIRROR_ERROR
        row = mirror.state(ctx.patient)
        # With nothing held locally there is nothing to tell: that stays "cannot be opened", not "nothing remembered".
        if mirror.blocked(row) or not memory_items.project(ctx.patient, row["snapshot"]):
            raise _unavailable() from None
    except MemoryRejected as e:
        raise _rejected(e) from None
    snapshot = row["snapshot"]
    projected = memory_items.groups(ctx.patient, snapshot)
    withheld = _withheld_sources(ctx.patient, snapshot)
    groups = {c: [_out_line(ln, withheld) for ln in projected[c]] for c in CATEGORIES}
    total = sum(len(v) for v in groups.values())
    res = {"data": {"groups": groups, "labels": dict(CATEGORY_LABELS), "total": total,
                    "source": "cloud_verified" if cloud else "local"}, "as_of": clock.real.iso()}
    if warning:
        res["warnings"] = [warning]
    if not total:
        res["say"] = "我还没记什么。"
    return res


HANDLERS = {"mem_open": mem_open, "mem_remember": mem_remember, "mem_recall": mem_recall,
            "mem_forget": mem_forget, "mem_update": mem_update, "mem_list": mem_list}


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
    stamp = clock.real.iso()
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
    """Return the patient's opening context and its wall-clock fetch time."""
    epoch = _read_epoch(patient)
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
    result = await asyncio.shield(task)
    if _read_epoch(patient) != epoch:
        raise Unavailable("memory reset during context refresh")
    return result


async def close_context_cache():
    loop = asyncio.get_running_loop()
    tasks = [task for task in (*_context_tasks, *_pulling.values(), *_remembering.values(),
                              *_confirming.values(), *_saving.values(), *_deleting.values()) if task.get_loop() is loop]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    _contexts.clear()


async def _list_cached(patient: str) -> dict:
    epoch = _read_epoch(patient)
    hit = _CACHE.get(patient)
    if hit and monotonic() - hit[0] < CACHE_TTL_S:
        return hit[1]
    data = await _platform(_adapter().list(patient))
    if _read_epoch(patient) != epoch:
        raise Unavailable("memory reset during list")
    _CACHE[patient] = (monotonic(), data)
    return data


async def submit_turn_for(patient: str, turn: list[dict], *, request_id: str | None = None,
                          candidate=None, save_candidate=None) -> dict:
    """Forward one finished turn: only the patient's own words go to memory.
    Returns {accepted, job_id?, state?, kept, dropped}. Raises Unavailable when the platform is down."""
    if not memory_items.enabled(patient):
        return {"accepted": False, "reason": "disabled", "kept": 0, "dropped": len(turn)}
    messages = patient_messages(turn)
    dropped = sum(1 for m in turn or [] if m.get("role") == "user") - len(messages)
    if not messages:
        return {"accepted": False, "reason": "no_patient_words", "kept": 0, "dropped": max(dropped, 0)}
    try:
        async with _mutation(patient):
            if not memory_items.enabled(patient):
                return {"accepted": False, "reason": "disabled", "kept": 0, "dropped": len(turn)}
            adapter = _adapter()
            if isinstance(adapter, PlatformAdapter):
                operation = adapter.submit_turn(patient, messages, candidate=candidate, save_candidate=save_candidate)
            elif request_id is not None:
                operation = adapter.submit_turn(patient, messages, request_id=request_id)
            else:
                operation = adapter.submit_turn(patient, messages)
            r = await _platform(operation, WRITE_TIMEOUT)
            _read_epoch(patient)
            if turn_confirmed(r):
                mirror.change(patient)
                _invalidate(patient)
    except MemoryRejected as exc:
        if request_id is not None:
            raise
        raise _rejected(exc) from None
    return {**r, "kept": len(messages), "dropped": max(dropped, 0)}


def turn_confirmed(result):
    return result.get("confirmed") or result.get("state") == "completed"


async def verify_turn_for(patient, record_ids, candidate, save_ids):
    epoch = _read_epoch(patient)
    adapter = _adapter()

    async def readback(ids):
        if not ids and candidate and isinstance(adapter, PlatformAdapter):
            ids = await adapter.turn_record_ids(patient, candidate)
            if ids:
                save_ids(ids)
        verify = getattr(adapter, "turn_readable", None)
        return bool(ids and verify and await verify(patient, ids))

    readable = await _platform(readback(record_ids), MIRROR_TIMEOUT)
    if _read_epoch(patient) != epoch:
        raise Unavailable("memory reset during turn readback")
    return readable


async def memory_view(patient: str) -> dict:
    """What 我的记忆 shows: groups about/habit/doing, each line
    {line_id, text, category, date, original, status: active|forgotten, restorable}."""
    data = await _list_cached(patient)
    projected = memory_items.project(patient, data, hidden=True)
    groups: dict[str, list[dict]] = {}
    for c in CATEGORIES:
        lines = []
        for ln in projected:
            if ln["category"] != c or ln.get("forgotten"):
                continue
            o = _out_line(ln)
            o.update(status="active", restorable=False)
            lines.append(o)
        for ln in [*data.get("forgotten", []), *(line for line in projected if line.get("forgotten"))]:
            if ln["category"] == c:
                o = _out_line(ln)
                o.update(status="forgotten", restorable=bool(ln.get("restorable", True)))
                lines.append(o)
        groups[c] = lines
    return {"groups": groups, "labels": dict(CATEGORY_LABELS),
            "total": sum(1 for g in groups.values() for ln in g if ln["status"] == "active"),
            "server_time": clock.real.iso(), "today": str(clock.real.today())}


async def orbit_view(patient: str) -> dict:
    """Star-map view: active lines with category and created_at only (no text)."""
    data = await _list_cached(patient)
    lines = [{"line_id": ln["line_id"], "category": ln["category"], "created_at": ln.get("created_at")}
             for ln in memory_items.project(patient, data)]
    counts = {c: sum(1 for x in lines if x["category"] == c) for c in CATEGORIES}
    return {"patient": patient, "lines": lines, "counts": counts, "server_time": clock.real.iso()}


def _remember_key(text):
    normalized = "".join(unicodedata.normalize("NFKC", text).casefold().split()).rstrip("。.!！?？")
    return sha256(normalized.encode()).hexdigest() if normalized else None


async def remember_line(patient: str, text: str, category: str | None, source_text: str | None,
                        *, request_id: str | None = None, on_start=None) -> dict:
    normalized = "；".join(memory_sentences(text))
    if not normalized:
        raise ToolError("invalid_argument", "想记什么？再说一次吧。")
    try:
        async with _mutation(patient) as epoch:
            if not memory_items.enabled(patient):
                raise ToolError("disabled", "你关了记忆，在‘我的记忆’底下能打开。")
            return await _remember_line(patient, normalized, category, source_text or text, request_id, epoch, on_start=on_start)
    except Unavailable:
        raise _unavailable() from None


async def _remember_line(patient, text, category, source_text, request_id, epoch, *,
                         on_start=None, replacing=None):
    key = _remember_key(text)
    for line in mirror.active(mirror.state(patient)["snapshot"]):
        if line["line_id"] != replacing and key and key in (line.get("remember_key"), _remember_key(line["text"])):
            return {"line_id": line["line_id"], "category": line["category"],
                    "pending": bool(line.get("pending")), "saving": bool(line.get("saving")),
                    "already": True, "message_id": line.get("message_id")}
    said_at = clock.real.iso()
    provisional = f"mem:pending-{request_id}" if request_id else None

    def pending_receipt():
        return {"line_id": provisional, "category": category or default_category(),
                "message_id": remember_message_id(request_id), "pending": True, "saving": True}

    if on_start and provisional:
        on_start(lambda: _record_remember(patient, pending_receipt(), text, source_text, said_at))
    try:
        result = await _platform(_adapter().remember(patient, text, category, source_text,
                                                     request_id=request_id, said_at=said_at), REMEMBER_WRITE_TIMEOUT)
    except (PlatformTimeout, RememberUnconfirmed):
        if not request_id or mirror.blocked(mirror.state(patient)):
            raise _unavailable() from None
        result = pending_receipt()
        _finish_save_later(patient, text, category, source_text, request_id, said_at, provisional, epoch)
    except (Unavailable, MemoryRejected) as exc:
        if provisional:
            mirror.change(patient, old_id=provisional)
        if isinstance(exc, MemoryRejected):
            raise _rejected(exc) from None
        raise _unavailable() from None
    if mirror.blocked(mirror.state(patient)):
        raise _unavailable()
    _record_remember(patient, result, text, source_text, said_at, old_id=provisional)
    return {key: value for key, value in result.items() if key != "_line"}


async def forget_line(patient: str, line_id: str | None, text: str | None = None) -> dict:
    """Forget a line and publish its event."""
    try:
        async with _mutation(patient):
            return await _forget_line(patient, line_id, text)
    except Unavailable:
        raise _unavailable() from None


async def _forget_line(patient, line_id, text=None):
    if not line_id and text:
        match = next((item for item in memory_items.project(patient, mirror.state(patient)["snapshot"])
                      if item["text"] == text), None)
        if match:
            line_id = match["line_id"]
    if line_id and "~" in line_id:
        result = memory_items.change(patient, line_id, forgotten=True)
        if not result["already"]:
            _publish("xiaoyin.memory_forget", patient, {"line_id": line_id}, f"SuperLine 忘掉了{_who(patient)}的一条记忆")
        return result
    try:
        r = await _platform(_adapter().forget(patient, line_id, text), WRITE_TIMEOUT)
    except Unavailable:
        raise _unavailable() from None
    except MemoryRejected as exc:
        pending = next((line for line in mirror.active(mirror.state(patient)["snapshot"])
                        if line["line_id"] == line_id and line.get("pending") and line.get("message_id")), None)
        if exc.code != "not_found" and exc.status != 404 or pending is None:
            raise _rejected(exc) from None
        # The platform has not written this line yet: hide it now so it stays hidden once it appears.
        memory_items.suppress(patient, pending["message_id"])
        _invalidate(patient)
        _publish("xiaoyin.memory_forget", patient, {"line_id": line_id}, f"SuperLine 忘掉了{_who(patient)}的一条记忆")
        return {"line_id": line_id, "restorable": False, "already": True, "local": True}
    finally:
        _invalidate(patient)
    if mirror.blocked(mirror.state(patient)):
        raise _unavailable()
    _move_line(patient, r, line_id, forgetting=True, statement=text)
    if not r.get("already"):
        _publish("xiaoyin.memory_forget", patient, {"line_id": r.get("line_id")}, f"SuperLine 忘掉了{_who(patient)}的一条记忆")
    return {key: value for key, value in r.items() if key != "_line"}


async def restore_line(patient: str, line_id: str) -> dict:
    """Page action: restore a forgotten line."""
    try:
        async with _mutation(patient):
            return await _restore_line(patient, line_id)
    except Unavailable:
        raise _unavailable() from None


async def _restore_line(patient, line_id):
    local = next((line for line in memory_items.project(patient, mirror.state(patient)["snapshot"], hidden=True)
                  if line["line_id"] == line_id), None)
    if "~" in line_id or local and local.get("forgotten"):
        return memory_items.change(patient, line_id, forgotten=False)
    try:
        r = await _platform(_adapter().restore(patient, line_id), WRITE_TIMEOUT)
    except Unavailable:
        raise _unavailable() from None
    except MemoryRejected as exc:
        raise _rejected(exc) from None
    finally:
        _invalidate(patient)
    if mirror.blocked(mirror.state(patient)):
        raise _unavailable()
    _move_line(patient, r, line_id)
    return {key: value for key, value in r.items() if key != "_line"}


def _move_line(patient, result, old_id, *, forgetting=False, statement=None):
    snapshot = mirror.state(patient)["snapshot"]
    new_id = result.get("line_id")
    line = result.get("_line")
    if line is None and new_id:
        line = next((candidate for candidate in mirror.active(snapshot) + snapshot.get("forgotten", [])
                     if candidate["line_id"] in {old_id, new_id}), None)
    if line:
        line = {**line, "line_id": new_id, "pending": False}
        if forgetting:
            line["restorable"] = result.get("restorable", True)
        else:
            line.pop("restorable", None)
            line.pop("forgotten_at", None)
    prior = next((candidate for candidate in mirror.active(snapshot) if candidate["line_id"] == old_id), None)
    mirror.change(patient, line=line, old_id=old_id, forgotten=forgetting,
                  statement=statement if new_id is None else None)
    if prior:
        # The same words still waiting to be written (a second save of one sentence): forgetting or changing the
        # line takes them too, or they come back as if nothing had been forgotten. Hidden for good, so the record
        # that may yet appear for them stays hidden as well.
        for twin in mirror.active(mirror.state(patient)["snapshot"]):
            if twin.get("pending") and twin["line_id"] != new_id and _squash(twin["text"]) == _squash(prior["text"]):
                if twin.get("message_id"):
                    memory_items.suppress(patient, twin["message_id"])
                mirror.change(patient, old_id=twin["line_id"])


async def edit_line(patient, line_id, text, category, source_text):
    normalized = memory_sentences(text)
    if not normalized:
        raise ToolError("invalid_argument", "这条还没填内容。")
    try:
        async with _mutation(patient) as epoch:
            if "~" in line_id:
                if len(normalized) != 1 or category is not None and category != memory_items.choose(patient, line_id)["category"]:
                    raise ToolError("invalid_argument", "这里一次改一件事。")
                return {"remembered": memory_items.change(patient, line_id, text=normalized[0])}
            lines = mirror.active(mirror.state(patient)["snapshot"])
            matches = _resolve_lines(lines, line_id, None)
            if not matches:
                stored = await _platform(_adapter().list(patient), WRITE_TIMEOUT)
                matches = _resolve_lines(mirror.active(stored), line_id, None)
            if len(matches) != 1:
                raise ToolError("not_found", "这条暂时找不到了，再打开看看。")
            original = matches[0]
            replacement = "；".join(normalized)
            if category in (None, original["category"]) and _remember_key(replacement) == _remember_key(original["text"]):
                return {"remembered": {"line_id": original["line_id"], "already": True}}
            category = category or original["category"]
            source_text = source_text or (original.get("source") or {}).get("text")
            remembered = await _remember_line(patient, replacement, category, source_text, None, epoch,
                                              replacing=original["line_id"])
            try:
                forgotten = await _forget_line(patient, original["line_id"])
            except Exception:
                if not remembered.get("already") and not mirror.blocked(mirror.state(patient)):
                    try:
                        await _forget_line(patient, remembered["line_id"])
                    except ToolError:
                        log.exception("memory edit rollback failed")
                raise
            return {"forgotten": forgotten, "remembered": remembered}
    except Unavailable:
        raise _unavailable() from None
