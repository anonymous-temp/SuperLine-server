"""Operator console, time machine, and patient reset."""
import asyncio
import logging
import math
import os
from datetime import timedelta
from html import escape

from .. import clock, db, ids, ledger, seeds
from ..config import CONFIG
from ..hospital import bookings, page
from ..tools import memory, trials
from . import confirmations, problem, read_json
from .audit import AuditRoute as Route
from .auth import operator, operator_required, respond, with_operator_cookie

log = logging.getLogger(__name__)
_clock_replay: asyncio.Task | None = None


def _busy():
    return _clock_replay is not None and not _clock_replay.done()


async def drain_clock_replay():
    if _busy():
        await asyncio.gather(_clock_replay, return_exceptions=True)


def _clock_completed(before, target, text):
    event = {"kind": "system.clock", "source": "system",
             "actor": {"type": "system", "id": "clock"},
             "data": {"from": clock.iso(before), "to": clock.iso(target), "rate": clock.rate()},
             "text": text}
    with db.tx() as conn:
        ledger.reserve_events(conn, [event])
    ledger.publish_pending()


async def _replay(days):
    before, target = await clock.advance(days=days)
    _clock_completed(before, target, "时间机补跑已完成。")


def _report_replay_failure(task):
    global _clock_replay
    if _clock_replay is task:
        _clock_replay = None
    if not task.cancelled() and (error := task.exception()) is not None:
        log.error("clock replay failed", exc_info=error)


def _adjust(data):
    global _clock_replay
    days, rate = data.get("advance_days"), data.get("rate")
    if days is None and rate is None:
        raise ledger.RuleError("invalid_argument", "请填写前进天数或速度")
    for value in (days, rate):
        if value is not None and (type(value) not in (int, float) or value <= 0 or value > 1000000 or not math.isfinite(value)):
            raise ledger.RuleError("invalid_argument", "请填写有效的正数")
    if rate is not None and rate > 300:
        raise ledger.RuleError("invalid_argument", "速度最多为 300 倍")
    before = clock.now()
    if days is not None:
        try:
            jump = timedelta(days=days)
            if not jump:
                raise ValueError
            before + jump
        except (OverflowError, ValueError) as exc:
            raise ledger.RuleError("invalid_argument", "前进天数超出范围") from exc
    if _busy():
        raise ledger.RuleError("clock_busy", "时间机正在补跑，请在完成后再调整", retry=True)
    if rate is not None:
        clock.set_rate(rate)
    if days is None:
        _clock_completed(before, clock.now(), "服务端时钟已调整。")
        return clock.state(), 200
    # Move the simulation clock inline. The population listener yields before replay.
    task = asyncio.Task(_replay(days), loop=asyncio.get_running_loop(), name="clock-replay", eager_start=True)
    if task.done():
        task.result()
        return clock.state(), 200
    _clock_replay = task
    task.add_done_callback(_report_replay_failure)
    return {**clock.state(), "status": "accepted"}, 202


@operator_required
async def adjust(request):
    try:
        state, status = _adjust(await read_json(request))
        return respond(state, status, stamp=clock.now())
    except ledger.RuleError as exc:
        return problem(exc, 409 if exc.error["code"] == "clock_busy" else None)


def _mint(data):
    patient = data.get("patient")
    if not isinstance(patient, str) or not ids.PATIENT_RE.fullmatch(patient):
        raise ledger.RuleError("invalid_argument", "就诊人编号有误")
    kind = data.get("kind")
    if kind == "proposal":
        bookings.require_access(patient)
    with db.tx() as conn:
        return confirmations.mint(conn, patient, kind, data.get("ref"))


def _operator_confirm_enabled():
    return os.getenv("SUPERLINE_OPERATOR_CONFIRM") == "1"


def _console(note="", *, status=200):
    from ..proxy import usage

    used = "".join(
        f"<li>{escape(row['date'])} · {escape(row['model'])} · {row['calls']} 次请求<br>"
        f"输入 {row['prompt_tokens']} · 输出 {row['completion_tokens']} · 缓存 {row['cached_tokens']}</li>"
        for row in usage()
    )
    message = f'<p role="status">{escape(note)}</p>' if note else ""
    confirm_panel = """<section class="panel"><h2>签发确认凭证</h2>
<form method="post" action="/admin/confirm">
<label>就诊人编号<input name="patient" required pattern="P[0-9]{6}"></label>
<label>项目类型<select name="kind"><option value="proposal">预约</option><option value="trial">试验核对</option></select></label>
<label>项目编号<input name="ref" required></label><button>签发凭证</button></form></section>""" if _operator_confirm_enabled() else ""
    seed_options = "".join(f'<option value="{escape(name)}">{escape(name)}</option>' for name in seeds.names())
    return page("Super-Line 运维台", f"""{message}
<p><a href="/admin/feedback">意见反馈</a> · <a href="/api/v1/usage">模型用量</a></p>
<section class="panel"><h2>时间机</h2><p>当前时间 {clock.iso()} · {clock.rate():g} 倍速</p>
<form method="post" action="/admin/clock">
<label>前进天数<input name="advance_days" type="number" min="0.0001" step="any"></label>
<label>速度倍数<input name="rate" type="number" min="0.01" max="300" step="any"></label><button>应用</button>
</form></section>
{confirm_panel}
<section class="panel"><h2>重置就诊人的数据</h2>
<p>清除这位就诊人的账本、随访、预约、提醒、上传文件和平台记忆；选了样例资料就再按它写入。平台记忆清除后无法恢复。</p>
<form method="post" action="/admin/reset"><label>就诊人编号<input name="patient" required pattern="P[0-9]{6}"></label>
<label>样例资料<select name="seed"><option value="">不写入</option>{seed_options}</select></label>
<label>再输一次编号确认<input name="confirm" required></label>
<button>重置</button></form></section>
<section class="panel"><h2>模型用量</h2>{f"<ul>{used}</ul>" if used else "<p>暂无调用记录。</p>"}</section>""", status=status, operator=True)


async def console(request):
    token, fresh = operator(request)
    if not token:
        return page("请先登录运维台", "", status=401, operator=True)
    if fresh:
        return with_operator_cookie(request, None, True, redirect=True)
    return _console()


@operator_required
async def adjust_form(request):
    async with request.form(max_fields=4, max_files=0) as form:
        try:
            changes = {key: float(form[key]) for key in ("advance_days", "rate") if form.get(key)}
            _, status = _adjust(changes)
        except (ValueError, ledger.RuleError) as exc:
            message = str(exc) if isinstance(exc, ledger.RuleError) else "请填写有效的正数"
            return _console(message, status=409 if isinstance(exc, ledger.RuleError) and exc.error["code"] == "clock_busy" else 400)
    return _console("时间已更新，正在补跑。" if status == 202 else "时间已更新。", status=status)


@operator_required
async def mint(request):
    as_json = request.headers.get("content-type", "").startswith("application/json")
    if not _operator_confirm_enabled():
        error = ledger.RuleError("confirm_invalid", "运维签发未启用")
        return problem(error, 403) if as_json else _console(str(error), status=403)
    if as_json:
        try:
            _mint(await read_json(request))
            return respond({"status": "issued"})
        except ledger.RuleError as exc:
            return problem(exc)
    async with request.form(max_fields=4, max_files=0) as form:
        try:
            _mint(form)
        except ledger.RuleError as exc:
            return _console(str(exc), status=400)
        return _console("确认凭证已签发。")


async def _reset_patient(patient, seed):
    """Reset one patient and optionally seed him from a seed file; then clear his platform memory subject."""
    result = seeds.reset_and_seed(patient, seed)
    jobs = result.pop("jobs")
    if jobs:
        await trials.after_patient_reset(jobs)
    memory.start_reset(patient)
    return {**result, "removed_jobs": len(jobs)}


@operator_required
async def reset(request):
    async with request.form(max_fields=4, max_files=0) as form:
        patient, seed, again = form.get("patient"), form.get("seed") or None, form.get("confirm")
    if not isinstance(patient, str) or not ids.PATIENT_RE.fullmatch(patient) or again != patient:
        return _console("请输入正确的就诊人编号，并再输一次确认。", status=400)
    try:
        await _reset_patient(patient, seed)
    except seeds.SeedError as exc:
        return _console(str(exc), status=400)
    return _reset_result(patient)


def _reset_result(patient):
    status, reason = memory.reset_status(patient)
    if status is None:
        return _console("还没有重置记录。")
    link = f"/admin/reset/status?patient={patient}"
    if status == "pending":
        detail = f'<p role="status">正在清除平台记忆… <a href="{link}">查看进度</a></p>'
    elif status == "failed":
        detail = (f'<p role="alert">平台记忆没清掉：{escape(reason)}</p>'
                  f'<form method="post" action="/admin/reset/retry"><input type="hidden" name="patient" value="{patient}">'
                  '<button>再试一次清平台记忆</button></form>')
    else:
        detail = '<p role="status">平台记忆已清除。</p>'
    response = page(f"{patient} 的数据重置结果",
                    f'<p>本机数据已重置。</p>{detail}<p><a href="/admin/">返回运维台</a></p>', operator=True)
    if status == "pending":
        response.headers["Refresh"] = f"2; url={link}"
    return response


def _patient_param(value):
    return value if isinstance(value, str) and ids.PATIENT_RE.fullmatch(value) else None


@operator_required
async def reset_progress(request):
    patient = _patient_param(request.query_params.get("patient"))
    return _reset_result(patient) if patient else _console("请指定就诊人编号。", status=400)


@operator_required
async def reset_retry(request):
    async with request.form(max_fields=2, max_files=0) as form:
        patient = _patient_param(form.get("patient"))
    if not patient:
        return _console("请指定就诊人编号。", status=400)
    memory.retry_reset(patient)
    return _reset_result(patient)


@operator_required
async def reseed(request):
    """Reset any patient and seed him from `data/seed/patients/<seed>.json` (`{"seed": null}` resets only)."""
    patient = _patient_param(request.path_params["pid"])
    if not patient:
        return respond({"error": {"code": "invalid_argument", "message": "就诊人编号有误"}}, 400)
    try:
        data = await read_json(request)
        result = await _reset_patient(patient, data.get("seed"))
    except ledger.RuleError as exc:
        return problem(exc)
    except seeds.SeedError as exc:
        return respond({"error": {"code": "invalid_argument", "message": str(exc), "allowed": seeds.names()}}, 400)
    status, _ = memory.reset_status(patient)
    return respond({**result, "memory_reset": status})


@operator_required
async def memory_stats(request):
    from ..tools.turn_queue import stats

    return respond(stats())


def routes():
    return [
        Route("/api/v1/clock", adjust, methods=["POST"]),
        Route("/api/v1/memory/stats", memory_stats),
        Route("/admin/", console), Route("/admin/clock", adjust_form, methods=["POST"]),
        Route("/admin/confirm", mint, methods=["POST"]), Route("/admin/reset", reset, methods=["POST"]),
        Route("/admin/reset/status", reset_progress), Route("/admin/reset/retry", reset_retry, methods=["POST"]),
        Route("/admin/patients/{pid}/reseed", reseed, methods=["POST"]),
    ]
