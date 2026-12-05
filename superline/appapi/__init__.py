"""Authenticated superline device API and inbox scheduling."""
import asyncio
import logging
import time
from datetime import timedelta

from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from python_multipart.exceptions import MultipartParseError

from .. import clock, db, ids, ledger, phone_login, profile
from ..config import CONFIG
from ..hospital import bookings, reports
from ..integrations.base import Unavailable
from ..medical import bootstrap_fields
from ..medical.persona import greeting, persona_for
from . import activity, audit, confirmations, store, uploads
from .audit import AuditRoute as Route
from .auth import PAGES, device_required, respond
from .date_context import date_table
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
                  "confirm_required": 403, "feature_unavailable": 403, "unavailable": 503}.get(exc.error["code"], 400)
    return respond({"error": exc.error}, status)


def dispatch_due():
    now = clock.real.iso()
    effects = []
    with db.tx() as conn:
        reports.settle(conn, effects, now)
        store.activate_due(conn, now)
        ledger.reserve_events(conn, effects)
    ledger.publish_pending()
    # A held proposal can expire without a request: recompute every patient currently marked busy.
    for patient in activity.busy_patients():
        activity.refresh(patient)


async def scheduler():
    from .. import errands

    while True:
        await asyncio.sleep(1)
        try:
            dispatch_due()
        except Exception:
            log.exception("inbox scheduler failed")
        try:
            errands.sweep()
        except Exception:
            log.exception("errand sweep failed")


def _log_future_records():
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
        for patient, count, latest in conn.execute(
            f"SELECT patient, count(*), max({column}) FROM {table} WHERE {column}>? {condition} GROUP BY patient",
            (now,),
        ):
            log.warning("patient records ahead of wall time patient=%s field=%s.%s count=%d latest=%s",
                        patient, table, column, count, latest)


def init():
    from ..app import register_shutdown, register_startup
    from ..account_deletion import resume as resume_deletions
    from ..tools import memory, turn_queue

    register_shutdown(shutdown)
    register_startup(scheduler)
    register_startup(resume_deletions)
    register_startup(memory.warm_memory)
    register_startup(turn_queue.run)
    uploads.init()
    reports.clean_legacy_copy()
    _log_future_records()
    dispatch_due()


async def shutdown():
    from .admin import drain_clock_replay

    await drain_clock_replay()


# Installed 1.0.2 and 1.0.3 crash a few seconds after launch when the voice block is present on a phone that has a speech
# engine (a Compose fault in the voice-call button, fixed in build 104). Those builds send no build number; 1.0.4 and later
# send X-SuperLine-Build. Without the voice block the old builds stay open (without voice) long enough to update.
VOICE_MIN_BUILD = 104
# App builds up to 104 refuse a news card whose body is not exactly three sentences and show 「这张卡没打开」; the
# rewrite writes as many as the item needs. Those builds are handed the same text in three parts. Delete with 1.0.4.
NEWS_ANY_LENGTH_BUILD = 105
# Cloud errands (docs/design/cloud-local-phones.md): builds before 106 do not know `cloud_errands` or `delegate_task`'s
# `where`; they are never offered it, and never get an `errand_step` inbox row (only executor accounts do).
CLOUD_MIN_BUILD = 106


def three_sentences(sentences, source):
    parts = [part for part in sentences if isinstance(part, str) and part.strip()]
    if len(parts) > 3:
        return [parts[0], parts[1], "".join(parts[2:])]
    origin = [f"出处：{source['name']}。"] if isinstance(source, dict) and source.get("name") else []
    dated = [f"日期：{source['date']}。"] if isinstance(source, dict) and source.get("date") else []
    return (parts + origin + dated + ["原文见出处链接。"] * 3)[:3]


def app_build(request):
    value = request.headers.get("x-superline-build", "")
    return int(value) if value.isdigit() and len(value) <= 6 else 0


def bootstrap_clock(stamp):
    return {"mode": "real", "server_time": clock.real.iso(stamp), "today": stamp.date().isoformat(),
            "date_table": date_table(stamp.date()), "tz": clock.WALL_TZ.key}


@device_required
async def bootstrap(request):
    from .. import voice_realtime
    from .. import errands
    from ..proxy import policy as model_policy
    from ..tools.memory import refresh_memory

    patient, token = request.state.patient, request.state.device_token
    refresh_memory(patient)
    stamp = clock.real.now()
    base = CONFIG.public_base_for(request)
    api_base = CONFIG.app_api_base or request.scope.get("superline.request_base") or str(request.base_url).rstrip("/")
    fields = bootstrap_fields(base, patient)
    build = app_build(request)
    if build < VOICE_MIN_BUILD:
        fields.pop("voice", None)
    elif call := voice_realtime.bootstrap_block(base, build):
        # Read by build 107 and later: the realtime call, with the ordinary call as its fallback.
        fields["voice"]["realtime_call"] = call
    persona = persona_for(patient)
    record = profile.get(patient)
    fields["medical_layer"] = {**fields["medical_layer"], "persona": persona}
    if actions := record.get("quick_actions"):
        fields["medical_layer"]["quick_actions"] = list(actions)
    if errands.is_executor(patient):
        # A cloud phone's service account: executor mode, and no medical layer (no patient tools, pushes or chat turns).
        fields["medical_layer"]["enabled"] = False
        fields["executor"] = errands.executor_block(patient)
    elif app_build(request) >= CLOUD_MIN_BUILD and errands.advertised():
        fields["cloud_errands"] = {"enabled": True}
    return respond({
        **fields,
        "api_base": api_base,
        # `alias` is how the person wants to be addressed (profile record), or the patient id when none is recorded.
        "patient": {"id": patient, "alias": record.get("address_as") or patient},
        # "superline" is an identifier here: installed 1.0.2 apps require exactly this value. People see SuperLine.
        "assistant": {"name": "superline", "persona_prompt": persona, "greeting": greeting(patient)},
        # `vision` (read by build 105 and later): the managed model takes screenshots. Set per account in the model policy.
        "model": {"base_url": base + "/v1", "api_key": token, "main": CONFIG.managed_model, "options": [CONFIG.managed_model],
                  "vision": model_policy.vision(patient)},
        "mcp": {"url": base + "/mcp", "bearer": token, "allow_lan_http": True, "trust_readonly": True},
        # Bare page addresses: the app asks /app/v1/page-link for a tokenised link each time it opens a page
        # (a token in bootstrap would expire and the app's URL guard refuses query strings here).
        "pages": {page: f"{base}/m/{page}" for page in PAGES},
        "clock": bootstrap_clock(stamp),
        # The sign-in methods this server offers (the first-run page reads the same from GET /app/v1/auth/methods).
        **phone_login.methods(),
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
async def upcoming_reminders(request):
    now = clock.real.now()
    rows = db.connect().execute(
        """SELECT r.id,r.at,r.text,a.id AS appointment_id
           FROM reminders r LEFT JOIN external_appointments a ON a.reminder_id=r.id AND a.patient=r.patient
           WHERE r.patient=? AND r.fired_at IS NULL AND r.at BETWEEN ? AND ?
           ORDER BY r.at,r.id""",
        (request.state.patient, clock.real.iso(now), clock.real.iso(now + timedelta(days=7))),
    )
    reminders = [{"id": row["id"], "due_at": row["at"], "title": "预约提醒" if row["appointment_id"] else "提醒",
                  "body": row["text"]} for row in rows]
    return respond({"reminders": reminders}, stamp=now)


@device_required
async def get_inbox(request):
    from .. import errands

    errands.seen(request.state.patient)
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
    if data and data["type"] == "confirm.labs":
        uploads.enrich_card(request.state.patient, data, request.state.device_token)
    elif data and data["type"] == "push.trial":
        from ..tools import trials
        data["data"] = trials.refresh_stored_review(request.state.patient, data["data"])
    elif data and data["type"] == "push.news" and app_build(request) < NEWS_ANY_LENGTH_BUILD:
        body = data["data"]
        if isinstance(body.get("sentences"), list) and len(body["sentences"]) != 3:
            data["data"] = {**body, "sentences": three_sentences(body["sentences"], body.get("source"))}
    return respond(data) if data else respond({"error": "这张卡没打开，再试一次。"}, 404)


@device_required
async def proposal(request):
    try:
        bookings.require_access(request.state.patient)
        data = bookings.proposal(request.state.patient, request.path_params["proposal_id"])
    except ledger.RuleError as exc:
        return problem(exc)
    data["total_on_site_min_est"] = bookings.capacity.simulate(data["items"])["minutes_median"]
    return respond({**data, "what_happens": "点同意就约好了，记得按时去。"})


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
        if decision not in ("confirm", "decline"):
            raise ledger.RuleError("invalid_argument", "请在卡片上选择“同意”或“不同意”")
        patient = request.state.patient
        if kind == "labs":
            confirmations.reference("proposal", ref)
            if "request_id" in data and data["request_id"] is None:
                raise ledger.RuleError("invalid_argument", "请求编号格式有误")
            return respond(uploads.decide(patient, ref, decision, data.get("request_id")))
        if kind == "proposal":
            bookings.require_access(patient)
        confirmations.reference(kind, ref)
        if kind == "trial":
            from ..integrations.trials_catalogue import get

            trial = get(ref)
            if trial is None:
                raise ledger.RuleError("not_found", "找不到这个试验")
            ref = trial["trial_id"]
        with db.tx() as conn:
            if kind == "proposal":
                status = bookings.proposal(patient, ref, conn=conn)["status"]
                if status == "declined" and decision == "decline":
                    return respond({"decision": "decline", "status": "declined", "ref": ref,
                                    "proposal_id": ref, "say": "好，那先不约了。"})
                if status != "held":
                    raise ledger.RuleError("not_found", "这个号没了，重新挑个时间吧。")
            if decision == "confirm":
                return respond({"confirm_token": confirmations.mint(conn, patient, kind, ref)})
            conn.execute("UPDATE confirm_tokens SET used_at=? WHERE patient=? AND kind=? AND ref=? AND used_at IS NULL",
                         (clock.real.iso(), patient, kind, ref))
            if kind == "proposal":
                conn.execute("UPDATE proposals SET status='declined' WHERE id=?", (ref,))
            else:
                conn.execute(
                    "UPDATE cards SET data_json=json_set(data_json,'$.status','declined') "
                    "WHERE patient=? AND type='confirm.trial' AND json_extract(data_json,'$.trial_id')=?",
                    (patient, ref),
                )
    except ledger.RuleError as exc:
        return problem(exc)
    activity.refresh(patient)
    reply = {"decision": "decline", "status": "declined", "ref": ref}
    if kind == "proposal":
        reply.update(proposal_id=ref, say="好，那先不约了。")
    else:
        reply.update(trial_id=ref, say="好，那先不核对了。")
    return respond(reply)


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
    actions = {"delegated", "booking", "reminder", "memory"}
    cleaned = []
    for part in turn:
        message = {key: part[key] for key in ("role", "text", "ts")}
        action = part.get("action", data.get("action"))
        if part["role"] == "user" and isinstance(action, str) and action in actions:
            message["action"] = action
        cleaned.append(message)
    return req, cleaned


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


def upload_problem(reason, message, status=400):
    return respond({"error": message, "reason": reason, "message": message}, status)


@device_required
async def upload(request):
    started = time.monotonic()
    body_limit = uploads.MAX_UPLOAD + 65536
    try:
        body_size = int(request.headers.get("content-length", "0"))
    except ValueError:
        return upload_problem("invalid_upload", "文件大小有误，请重新上传。")
    if body_size > body_limit:
        return upload_problem("too_large", "文件超过 10 MB，请压缩或分开上传。", 413)
    if request.headers.get("content-type", "").split(";", 1)[0].lower() != "multipart/form-data":
        return upload_problem("invalid_upload", "没有收到报告文件，请重新上传。")

    class BodyTooLarge(MultiPartException):
        pass

    async def limited_stream():
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > body_limit:
                raise BodyTooLarge("upload too large")
            yield chunk

    try:
        form = await MultiPartParser(request.headers, limited_stream(), max_files=1, max_fields=2,
                                     max_part_size=8192).parse()
        try:
            file = form.get("file")
            if not isinstance(file, UploadFile):
                return upload_problem("invalid_upload", "没有收到报告文件，请重新上传。")
            content = await file.read(uploads.MAX_UPLOAD + 1)
            if len(content) > uploads.MAX_UPLOAD:
                return upload_problem("too_large", "文件超过 10 MB，请压缩或分开上传。", 413)
            name, mime = file.filename, file.content_type
        finally:
            await form.close()
        result = await uploads.process(request, name, mime, content)
    except BodyTooLarge:
        return upload_problem("too_large", "文件超过 10 MB，请压缩或分开上传。", 413)
    except (MultiPartException, MultipartParseError):
        return upload_problem("invalid_upload", "文件上传不完整，请重新上传。")
    except ledger.RuleError as exc:
        reason = exc.error["reason"]
        status = {"daily_budget_exhausted": 429, "too_large": 413}.get(reason, 503 if exc.code == "unavailable" else 400)
        return respond({"error": exc.error, "reason": reason, "message": exc.message}, status)
    except OSError:
        log.exception("upload processing failed")
        return upload_problem("storage_unavailable", "文件暂时无法保存，请稍后再试。", 503)
    return respond({**result, "elapsed_ms": round((time.monotonic() - started) * 1000, 2)}, 201)


@device_required
async def today(request):
    return respond()


def routes():
    from .. import errands
    from . import account, admin, feedback, ideas, snapshot

    return [
        Route("/app/v1/bootstrap", bootstrap), Route("/app/v1/page-link", page_link),
        Route("/app/v1/reminders/upcoming", upcoming_reminders),
        Route("/app/v1/inbox", get_inbox), Route("/app/v1/inbox/{id:int}/ack", ack, methods=["POST"]),
        Route("/app/v1/cards/{card_id}", card), Route("/app/v1/proposals/{proposal_id}", proposal),
        Route("/app/v1/consents/{trial_id}", consent), Route("/app/v1/confirm", confirm, methods=["POST"]),
        Route("/app/v1/turns", turns, methods=["POST"]), Route("/app/v1/uploads", upload, methods=["POST"]),
        Route("/app/v1/today", today), Route("/app/v1/snapshot", snapshot.get), Route("/app/v1/ideas", ideas.get), *account.routes(), *admin.routes(), *feedback.routes(),
        *errands.routes(),
    ]
