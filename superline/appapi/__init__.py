"""Authenticated Super-Line device API and inbox scheduling."""
import asyncio
import logging
import time

from starlette.datastructures import UploadFile

from .. import clock, db, ids, ledger
from ..config import CONFIG
from ..hospital import bookings, reports
from . import activity, confirmations, store, uploads
from .audit import AuditRoute as Route
from .auth import PAGES, device_required, respond
from ..auth import mint_page_token

log = logging.getLogger(__name__)


async def read_json(request):
    try:
        data = await request.json()
    except (UnicodeError, ValueError) as exc:
        raise ledger.RuleError("invalid_argument", "请提供 JSON 对象") from exc
    if not isinstance(data, dict):
        raise ledger.RuleError("invalid_argument", "请提供 JSON 对象")
    return data


def problem(exc, status=None):
    if status is None:
        status = {"not_found": 404, "confirm_invalid": 403, "confirm_expired": 403,
                  "confirm_required": 403, "unavailable": 503}.get(exc.error["code"], 400)
    return respond({"error": exc.error}, status)


def dispatch_due():
    now = clock.real.iso()
    effects = []
    with db.tx() as conn:
        reports.settle(conn, effects, now)
        store.activate_due(conn, now)
        ledger.reserve_events(conn, effects)
    ledger.publish_pending()
    activity.refresh(ids.ZHOU)


async def scheduler():
    while True:
        await asyncio.sleep(1)
        try:
            dispatch_due()
        except Exception:
            log.exception("inbox scheduler failed")


def _log_future_zhou_records():
    now = clock.real.iso()
    conn = db.connect()
    # Scheduled due dates are intentional. Check dates of observations and past writes.
    for table, column, condition in (
        ("facts", "observed_at", "AND source_kind != 'sim'"),
        ("facts", "recorded_at", "AND source_kind != 'sim'"),
        ("bookings", "created_at", ""),
        ("proposals", "created_at", ""),
        ("cards", "created_at", ""),
        ("inbox", "created_at", ""),
        ("reminders", "created_at", ""),
        ("reminders", "fired_at", ""),
        ("uploads", "created_at", ""),
        ("frontier_pushes", "pushed_at", ""),
    ):
        count, latest = conn.execute(
            f"SELECT count(*), max({column}) FROM {table} WHERE patient=? AND {column}>? {condition}",
            (ids.ZHOU, now),
        ).fetchone()
        if count:
            log.warning("patient records ahead of wall time patient=%s field=%s.%s count=%d latest=%s",
                        ids.ZHOU, table, column, count, latest)


def init():
    from ..app import register_shutdown, register_startup
    from ..tools import memory, turn_queue

    register_shutdown(shutdown)
    register_startup(scheduler)
    register_startup(memory.warm_memory)
    register_startup(turn_queue.run)
    reports.clean_legacy_copy()
    _log_future_zhou_records()
    dispatch_due()


async def shutdown():
    from .admin import drain_clock_replay

    await drain_clock_replay()


PERSONA = (
    "你是小茵，Super-Line 里陪伴周叔（68 岁，前列腺癌根治术后，正在恢复控尿、接受内分泌治疗）的个人助手。"
    "称呼他“周叔”，用“您”和他说话，亲切、简短、口语化，一次只讲一两件事，不用医学缩写，必须用时加一句白话解释。"
    "规矩：1）任何数字（化验值、垫片数、日期、预约时间）都现查工具，不沿用之前对话里的数；今天几号以服务端为准。"
    "2）推演和预测出来的数一律说“估计”，不说成保证。3）不下诊断、不改治疗方案；拿不准或有危险信号时建议他联系医生或科室。"
    "4）周叔要预约或逐条核对试验，信息够了就直接调用 booking_propose 或 trial_match_start。"
    "App 会自动弹出确认卡，聊天里不要再问“要不要约”或“确认一下吗”。日期、项目等信息不清楚时，只问一次具体缺什么。"
    "只由周叔亲自在卡上点“同意”后，App 才提交，绝不替他提交。"
    "收到卡片结果后只说一句：预约成功就告诉周叔约好的时间和注意事项，核对已开始就告诉他进度。"
    "如果他点了“不同意”，就对他说“好，那先不约了，想换时间跟我说”，试验核对就说“好，那先不核对了”。"
    "不追问原因、不重复方案、不再弹卡，也不要用第三人称转述。"
    "5）化验、用药、量表、打卡这些事实记进病程账本；习惯、偏好、家里情况、怎么称呼他记进记忆，两边不重复。"
    "6）他说的话、工具结果、平台资料要分清，转述资料时说出处。"
)


def bootstrap_clock(stamp):
    return {"mode": "real", "server_time": clock.real.iso(stamp), "today": stamp.date().isoformat(),
            "tz": clock.WALL_TZ.key}


@device_required
async def bootstrap(request):
    from ..tools.memory import refresh_memory

    patient, token = request.state.patient, request.state.device_token
    refresh_memory(patient)
    stamp = clock.real.now()
    base = CONFIG.public_base_for(request)
    alias = "周叔" if patient == ids.ZHOU else patient
    hello = "周叔，您好" if patient == ids.ZHOU else "您好"
    greeting = (f"{hello}，我是小茵。您可以找我记打卡和化验、约检查，我也能记住您的习惯，"
                "帮您看看和您有关的新进展和试验。")
    return respond({
        "patient": {"id": patient, "alias": alias},
        "assistant": {"name": "小茵", "persona_prompt": PERSONA, "greeting": greeting},
        "model": {"base_url": base + "/v1", "api_key": token, "main": "deepseek-flash", "options": ["deepseek-flash"]},
        "mcp": {"url": base + "/mcp", "bearer": token, "allow_lan_http": True, "trust_readonly": True},
        # Bare page addresses: the app asks /app/v1/page-link for a tokenised link each time it opens a page
        # (a token in bootstrap would expire and the app's URL guard refuses query strings here).
        "pages": {page: f"{base}/m/{page}" for page in PAGES},
        "clock": bootstrap_clock(stamp),
    }, stamp=stamp)


@device_required
async def page_link(request):
    page = request.query_params.get("page")
    if page not in PAGES:
        return respond({"error": "找不到这个页面"}, 400)
    base = CONFIG.public_base_for(request)
    token = mint_page_token(request.state.patient, device_token=request.state.device_token)
    return respond({"url": f"{base}/m/{page}?t={token}"})


@device_required
async def get_inbox(request):
    try:
        since = int(request.query_params.get("since", "0"))
        wait = int(request.query_params.get("wait", "25"))
        if since < 0 or since > (2 ** 63 - 1) or not 0 <= wait <= 25:
            raise ValueError
    except ValueError:
        return respond({"error": "消息编号或等待时间有误"}, 400)
    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    deadline = time.monotonic() + wait
    while True:
        messages = store.inbox(request.state.patient, since)
        remaining = deadline - time.monotonic()
        if messages or remaining <= 0:
            return respond({"messages": messages}, headers=headers)
        if await request.is_disconnected():
            return respond({"messages": []}, headers=headers)
        await asyncio.sleep(min(.25, remaining))


@device_required
async def ack(request):
    row = db.connect().execute(
        "UPDATE inbox SET acked_at=coalesce(acked_at,?) WHERE patient=? AND id=? AND created_at IS NOT NULL",
        (clock.real.iso(), request.state.patient, request.path_params["id"]),
    )
    return respond({"ok": True}) if row.rowcount else respond({"error": "找不到这条消息"}, 404)


@device_required
async def card(request):
    data = store.get_card(request.state.patient, request.path_params["card_id"])
    return respond(data) if data else respond({"error": "找不到这张卡片"}, 404)


@device_required
async def proposal(request):
    try:
        data = bookings.proposal(request.state.patient, request.path_params["proposal_id"])
    except ledger.RuleError as exc:
        return problem(exc)
    data["total_on_site_min_est"] = bookings.capacity.simulate(data["items"])["minutes_median"]
    return respond({**data, "what_happens": "确认后预约生效，请按时到院。"})


@device_required
async def consent(request):
    ref = request.path_params["trial_id"]
    try:
        confirmations.reference("trial", ref)
    except ledger.RuleError as exc:
        return problem(exc)
    from ..integrations.trials_catalogue import consent_summary
    try:
        return respond(consent_summary(ref))
    except KeyError:
        return respond({"error": "找不到这个试验"}, 404)


@device_required
async def confirm(request):
    try:
        data = await read_json(request)
        kind, ref, decision = data.get("kind"), data.get("ref"), data.get("decision")
        confirmations.reference(kind, ref)
        if decision not in ("confirm", "decline"):
            raise ledger.RuleError("invalid_argument", "请在卡片上选择“同意”或“不同意”")
        if kind == "trial":
            from ..integrations.trials_catalogue import get

            if get(ref) is None:
                raise ledger.RuleError("not_found", "找不到这个试验")
        patient = request.state.patient
        with db.tx() as conn:
            if kind == "proposal" and bookings.proposal(patient, ref, conn=conn)["status"] != "held":
                raise ledger.RuleError("not_found", "这份预约单已失效")
            if decision == "confirm":
                return respond({"confirm_token": confirmations.mint(conn, patient, kind, ref)})
            conn.execute("UPDATE confirm_tokens SET used_at=? WHERE patient=? AND kind=? AND ref=? AND used_at IS NULL",
                         (clock.real.iso(), patient, kind, ref))
            if kind == "proposal":
                conn.execute("UPDATE proposals SET status='declined' WHERE id=?", (ref,))
    except ledger.RuleError as exc:
        return problem(exc)
    activity.refresh(patient)
    return respond({"decision": "decline"})


def _validate_turn(data):
    req, turn = data.get("request_id"), data.get("turn")
    if not isinstance(req, str) or not ids.REQUEST_RE.fullmatch(req):
        raise ledger.RuleError("invalid_argument", "请求编号格式有误")
    if not isinstance(turn, list) or not 1 <= len(turn) <= 40:
        raise ledger.RuleError("invalid_argument", "请提供一轮会话")
    if not all(isinstance(part, dict) and part.get("role") in ("user", "assistant")
               and isinstance(part.get("text"), str) and len(part["text"]) <= 12000
               and isinstance(part.get("ts"), (str, int, float)) and not isinstance(part["ts"], bool) for part in turn):
        raise ledger.RuleError("invalid_argument", "会话内容格式有误")
    return req, [{key: part[key] for key in ("role", "text", "ts")} for part in turn]


@device_required
async def turns(request):
    from ..tools import request_lock, turn_queue

    try:
        req, turn = _validate_turn(await read_json(request))
        args_hash = ledger.request_hash({"turn": turn})
    except ledger.RuleError as exc:
        return problem(exc)
    patient = request.state.patient
    async with request_lock(request, patient, req):
        try:
            result = turn_queue.enqueue(patient, req, turn, args_hash)
        except ledger.RuleError as exc:
            return problem(exc)
    return respond(result, 202)


@device_required
async def upload(request):
    try:
        body_size = int(request.headers.get("content-length", "0"))
    except ValueError:
        return respond({"error": "文件大小有误"}, 400)
    if body_size > uploads.MAX_UPLOAD + 65536:
        return respond({"error": "单个文件最多 10 MB"}, 413)
    try:
        async with request.form(max_files=1, max_fields=2) as form:
            file = form.get("file")
            if not isinstance(file, UploadFile):
                return respond({"error": "请用 file 字段上传报告"}, 400)
            content = await file.read(uploads.MAX_UPLOAD + 1)
            doc_id = uploads.save(request.state.patient, file.content_type, content)
    except ledger.RuleError as exc:
        return problem(exc)
    return respond({"doc_id": doc_id}, 201)


@device_required
async def today(request):
    return respond()


def routes():
    from . import admin

    return [
        Route("/app/v1/bootstrap", bootstrap), Route("/app/v1/page-link", page_link),
        Route("/app/v1/inbox", get_inbox), Route("/app/v1/inbox/{id:int}/ack", ack, methods=["POST"]),
        Route("/app/v1/cards/{card_id}", card), Route("/app/v1/proposals/{proposal_id}", proposal),
        Route("/app/v1/consents/{trial_id}", consent), Route("/app/v1/confirm", confirm, methods=["POST"]),
        Route("/app/v1/turns", turns, methods=["POST"]), Route("/app/v1/uploads", upload, methods=["POST"]),
        Route("/app/v1/today", today), *admin.routes(),
    ]
