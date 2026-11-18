"""Operator console, time machine, and local patient reset."""
import asyncio
import math
import re
from datetime import timedelta
from html import escape


from .. import bus, clock, db, ids, ledger, population
from ..config import CONFIG
from ..hospital import page
from ..ledger.seed import restore_zhou
from . import confirmations, problem, read_json
from .audit import AuditRoute as Route
from .auth import operator, operator_required, respond, with_operator_cookie


async def _adjust(request, data):
    days, rate = data.get("advance_days"), data.get("rate")
    if days is None and rate is None:
        raise ledger.RuleError("invalid_argument", "请填写前进天数或速度")
    for value in (days, rate):
        if value is not None and (type(value) not in (int, float) or value <= 0 or value > 1000000 or not math.isfinite(value)):
            raise ledger.RuleError("invalid_argument", "请填写有效的正数")
    if rate is not None and rate > 300:
        raise ledger.RuleError("invalid_argument", "速度最多为 300 倍")
    if days is not None:
        try:
            jump = timedelta(days=days)
            if not jump:
                raise ValueError
            clock.now() + jump
        except (OverflowError, ValueError) as exc:
            raise ledger.RuleError("invalid_argument", "前进天数超出范围") from exc
    lock = getattr(request.app.state, "s1_clock_lock", None)
    if lock is None:
        lock = request.app.state.s1_clock_lock = asyncio.Lock()
    async with lock:
        before = clock.now()
        if days is not None:
            before, _ = await clock.advance(days=days)
        if rate is not None:
            clock.set_rate(rate)
        state = clock.state()
        bus.publish({"kind": "system.clock", "source": "system",
                     "actor": {"type": "system", "id": "clock"},
                     "data": {"from": clock.iso(before), "to": state["sim_time"], "rate": state["rate"]},
                     "text": "服务端时钟已调整。"})
        with db.tx() as conn:
            clock.save(conn)
            bus.save(conn)
    return state


@operator_required
async def adjust(request):
    try:
        return respond(await _adjust(request, await read_json(request)))
    except ledger.RuleError as exc:
        return problem(exc)


def _mint(data):
    patient = data.get("patient", ids.ZHOU)
    if not isinstance(patient, str) or not ids.PATIENT_RE.fullmatch(patient):
        raise ledger.RuleError("invalid_argument", "就诊人编号有误")
    with db.tx() as conn:
        return confirmations.mint(conn, patient, data.get("kind"), data.get("ref"))


def _console(note="", *, token=None, status=200):
    from ..proxy import usage

    used = "".join(
        f"<li>{escape(row['date'])} · {escape(row['model'])} · {row['calls']} 次请求<br>"
        f"输入 {row['prompt_tokens']} · 输出 {row['completion_tokens']} · 缓存 {row['cached_tokens']}</li>"
        for row in usage()
    )
    message = f'<p role="status">{escape(note)}</p>' if note else ""
    if token:
        message += f'<p><output>{escape(token)}</output></p>'
    return page("Super-Line 运维台", f"""{message}
<section class="panel"><h2>时间机</h2><p>当前时间 {clock.iso()} · {clock.rate():g} 倍速</p>
<form method="post" action="/admin/clock">
<label>前进天数<input name="advance_days" type="number" min="0.0001" step="any"></label>
<label>速度倍数<input name="rate" type="number" min="0.01" max="300" step="any"></label><button>应用</button>
</form></section>
<section class="panel"><h2>签发测试确认凭证</h2>
<form method="post" action="/admin/confirm">
<label>就诊人编号<input name="patient" value="P000043" required></label>
<label>项目类型<select name="kind"><option value="proposal">预约</option><option value="trial">试验核对</option></select></label>
<label>项目编号<input name="ref" required></label><button>签发凭证</button></form></section>
<section class="panel"><h2>重置周叔的数据</h2>
<p>清除周叔的随访、预约、提醒和上传文件，并恢复种子账本。</p>
<form method="post" action="/admin/reset"><label>输入 P000043 确认<input name="patient" required></label>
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
            await _adjust(request, changes)
        except (ValueError, ledger.RuleError) as exc:
            message = str(exc) if isinstance(exc, ledger.RuleError) else "请填写有效的正数"
            return _console(message, status=400)
    return _console("时间已更新。")


@operator_required
async def mint(request):
    if request.headers.get("content-type", "").startswith("application/json"):
        try:
            return respond({"confirm_token": _mint(await read_json(request))})
        except ledger.RuleError as exc:
            return problem(exc)
    async with request.form(max_fields=4, max_files=0) as form:
        try:
            token = _mint(form)
        except ledger.RuleError as exc:
            return _console(str(exc), status=400)
        return _console("测试凭证已签发。", token=token)


def _reset():
    patient = ids.ZHOU
    state = population.get_state()
    with state.lock:
        with db.tx() as conn:
            changes = conn.execute("SELECT field,old FROM transitions WHERE patient=? ORDER BY rowid DESC", (patient,)).fetchall()
            docs = [row[0] for row in conn.execute("SELECT id FROM uploads WHERE patient=?", (patient,))]
            for table in ("facts", "bookings", "proposals", "confirm_tokens", "inbox", "cards", "reminders",
                          "uploads", "hospital_reports", "hospital_sessions", "write_results", "tool_calls",
                          "transitions", "ledger_events", "frontier_pushes", "frontier_push_meta"):
                conn.execute(f"DELETE FROM {table} WHERE patient=?", (patient,))
            restore_zhou(conn)
        state.restore_patient(patient, changes)
    for doc in docs:
        if re.fullmatch(r"doc_[0-9a-f]{32}", doc):
            (CONFIG.home / "uploads" / doc).unlink(missing_ok=True)


@operator_required
async def reset(request):
    async with request.form(max_fields=2, max_files=0) as form:
        if form.get("patient") != ids.ZHOU:
            return _console("请输入正确的就诊人编号。", status=400)
        _reset()
    return _console("周叔的账本已恢复至初始记录。")


def routes():
    return [
        Route("/api/v1/clock", adjust, methods=["POST"]),
        Route("/admin/", console), Route("/admin/clock", adjust_form, methods=["POST"]),
        Route("/admin/confirm", mint, methods=["POST"]), Route("/admin/reset", reset, methods=["POST"]),
    ]
