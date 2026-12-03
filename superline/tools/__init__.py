"""MCP Streamable HTTP transport and extension registry.

A handler receives (patient, args) and returns data or a tool envelope, synchronously or
asynchronously. External packages can register handlers at import with register(name, handler).
"""
import asyncio
import inspect
import json
import logging
import re
import time
from datetime import datetime
from weakref import WeakValueDictionary

from starlette.responses import JSONResponse, Response

from .. import clock, db, ids, ledger, profile, wm
from ..appapi.audit import AuditRoute as Route
from ..appapi import activity, audit, confirmations
from ..appapi.auth import PRIVATE, device_required
from ..config import ROOT
from ..integrations.base import Unavailable
from . import care, knowledge, overview, records, registry, schedule

log = logging.getLogger(__name__)
CATALOGUE = json.loads((ROOT / "contracts/tools.json").read_text(encoding="utf-8"))["tools"]
SCHEMAS = {tool["name"]: tool for tool in CATALOGUE}
HANDLERS = {}
ATOMIC = {"ledger_add", "ledger_correct", "report_import", "checkin", "scale_submit",
          "booking_propose", "booking_submit", "reminder_set", "reminder_change", "reminder_cancel",
          "appointment_record", "condition_record"}
HOSPITAL_FEATURE = "simulated_hospital"
VERSIONS = ("2025-03-26", "2025-06-18")
MAX_REQUEST = 2 * 1024 * 1024
RESULT_FIELDS = {"ok", "data", "say", "card", "cards", "warnings", "duplicate", "error", "as_of"}


def catalogue(patient):
    plan = wm.care_plan(patient)
    hospital = patient and profile.simulated_hospital(patient)
    return [tool for tool in CATALOGUE if (
        hospital if tool.get("feature") == HOSPITAL_FEATURE else
        not tool.get("feature") or plan.get(tool["feature"])
    )]


def register(name, handler):
    registry.register(name, lambda ctx, args: handler(ctx.patient, args))
    return handler


def init():
    conn = db.connect()
    if "reason" not in {row["name"] for row in conn.execute("PRAGMA table_info(tool_calls)")}:
        conn.execute("ALTER TABLE tool_calls ADD COLUMN reason TEXT")


def _import_extensions():
    from .. import course_map
    from . import memory, news, trials, web
    for group in (records, care, schedule, knowledge, overview):
        for name, handler in group.HANDLERS.items():
            register(name, handler)
    for group in (memory, news, trials, web, course_map):
        for name, handler in group.HANDLERS.items():
            registry.register(name, handler)
    if HANDLERS.keys() != SCHEMAS.keys():
        raise RuntimeError("MCP handler names do not match the tool catalogue")


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _validate(value, schema, label):
    kind = schema.get("type")
    valid = {"object": dict, "string": str, "integer": int, "array": list, "boolean": bool}
    if kind in valid and type(value) is not valid[kind]:
        raise ledger.RuleError("invalid_argument", f"参数 {label} 的类型有误")
    if "enum" in schema and value not in schema["enum"]:
        raise ledger.RuleError("invalid_argument", f"参数 {label} 的取值有误", allowed=schema["enum"])
    if kind == "object":
        missing = [key for key in schema.get("required", []) if key not in value]
        if missing:
            raise ledger.RuleError("invalid_argument", "缺少参数 " + "、".join(missing))
        for key, field in schema.get("properties", {}).items():
            if key in value:
                _validate(value[key], field, key)
    elif kind == "string":
        if len(value) > schema.get("maxLength", len(value)) or ("pattern" in schema and not re.fullmatch(schema["pattern"], value)):
            raise ledger.RuleError("invalid_argument", f"参数 {label} 的格式或长度有误")
    elif kind == "integer":
        if not schema.get("minimum", value) <= value <= schema.get("maximum", value):
            raise ledger.RuleError("invalid_argument", f"参数 {label} 超出范围")
    elif kind == "array":
        if len(value) < schema.get("minItems", 0):
            raise ledger.RuleError("invalid_argument", f"参数 {label} 缺少内容")
        for index, item in enumerate(value):
            _validate(item, schema.get("items", {}), f"{label}[{index}]")


def _contains_number(value):
    if type(value) in (int, float):
        return True
    if isinstance(value, dict):
        return any(_contains_number(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_number(item) for item in value)
    return False


def _envelope(result, warnings, *, stamp=None):
    stamp = stamp or clock.real.now()
    if isinstance(result, dict) and RESULT_FIELDS.intersection(result):
        fields = {key: value for key, value in result.items() if key in RESULT_FIELDS}
    else:
        fields = {"data": result}
    timestamp = clock.real.iso(stamp)
    body = {**fields, "ok": fields.get("ok", "error" not in fields), "server_time": timestamp, "sim_time": timestamp,
            "today": stamp.date().isoformat()}
    if body["ok"]:
        body.setdefault("data", {})
    if _contains_number(fields):
        body.setdefault("as_of", body["server_time"])
    offered = body.get("warnings", [])
    body["warnings"] = [item for item in [*warnings, *offered] if isinstance(item, str)]
    return body


def request_lock(request, patient, req):
    locks = getattr(request.app.state, "s1_writes", None)
    if locks is None:
        locks = request.app.state.s1_writes = WeakValueDictionary()
    return locks.setdefault((patient, req), asyncio.Lock())


async def run_handler(request, name, args, spec, reason=None):
    patient = request.state.patient
    ctx = registry.ToolContext(patient, args.get("request_id"), reason)
    handler = HANDLERS[name]
    schema = spec["inputSchema"]
    if spec["annotations"]["readOnlyHint"]:
        _validate(args, schema, "arguments")
        result = handler(ctx, args)
        return await result if inspect.isawaitable(result) else result

    req = args.get("request_id")
    if not _safe_request_id(req, request.state.device_token):
        raise ledger.RuleError("invalid_argument", "请求编号格式有误")
    args_hash = ledger.request_hash(args)
    async with request_lock(request, patient, req):
        conn = db.connect()
        cached = ledger.replay(conn, patient, req, name, args_hash)
        if cached is not None:
            if name == "trial_match_start":
                from .trials import refresh_start_replay
                return refresh_start_replay(patient, cached)
            return cached
        if spec["annotations"].get("x-superline-confirm") and "confirm_token" in args and not isinstance(args["confirm_token"], str):
            raise ledger.RuleError("confirm_invalid", "确认凭证无效")
        _validate(args, schema, "arguments")
        result = handler(ctx, args)
        if inspect.isawaitable(result):
            result = await result
        if name not in ATOMIC and not (isinstance(result, dict) and (result.get("ok") is False or "error" in result)):
            if not isinstance(result, dict) or not RESULT_FIELDS.intersection(result):
                result = {"data": result}
            with db.tx() as tx:
                ledger.remember(tx, patient, req, name, args_hash, result)
        return result


def redact_reason(reason, device_token):
    """Audit text without credentials. No word boundaries: a confirmation token may end in "-" (token_urlsafe),
    where \\b never matches, and that is how a token once reached the audit log."""
    if not isinstance(reason, str):
        return None
    if device_token:
        reason = reason.replace(device_token, "[凭证]")
    return confirmations.TOKEN.sub("[凭证]", reason)[:300]


def _safe_request_id(value, device_token):
    return (isinstance(value, str) and ids.REQUEST_RE.fullmatch(value)
            and (not device_token or device_token not in value) and "cfm_" not in value)


def _record(request, name, request_id, reason, ok, started):
    token = request.state.device_token
    reason = redact_reason(reason, token)
    if token in name or "cfm_" in name:
        name = "[tool]"
    if not _safe_request_id(request_id, token):
        request_id = None
    fields = {
        "patient": request.state.patient, "tool": name[:64], "request_id": request_id,
        "reason": reason, "ok": ok, "ms": round((time.monotonic() - started) * 1000, 2),
        "sim_time": clock.real.iso(), "wall_ms": int(time.time() * 1000),
    }
    db.connect().execute(
        "INSERT INTO tool_calls(patient,tool,request_id,reason,ok,ms,sim_time,wall_ms) "
        "VALUES(:patient,:tool,:request_id,:reason,:ok,:ms,:sim_time,:wall_ms)", fields,
    )
    audit.record("tool_call", **fields)


def _without_model_metadata(value):
    """Keep the machine metadata in structured content and omit it from the model's text copy."""
    if isinstance(value, dict):
        return {key: _without_model_metadata(item) for key, item in value.items() if key not in {"estimate", "model"}}
    if isinstance(value, list):
        return [_without_model_metadata(item) for item in value]
    return value


async def call_tool(request, params):
    started = time.monotonic()
    name, raw = params.get("name"), params.get("arguments", {})
    reason = raw.get("reason") if isinstance(raw, dict) else None
    req = raw.get("request_id") if isinstance(raw, dict) else None
    warnings = []
    try:
        if not isinstance(name, str) or not isinstance(raw, dict):
            raise ledger.RuleError("invalid_argument", "工具名称或参数格式有误")
        spec = SCHEMAS.get(name)
        if spec is None:
            raise ledger.RuleError("not_found", "找不到这项工具")
        if spec.get("feature") == HOSPITAL_FEATURE:
            schedule.bookings.require_access(request.state.patient)
        elif (feature := spec.get("feature")) and not wm.care_plan(request.state.patient).get(feature):
            raise ledger.RuleError("feature_unavailable", "这项工具不适用于当前病种。")
        schema = spec["inputSchema"]
        args = {key: value for key, value in raw.items() if key in schema["properties"] and key != "reason"}
        if "reason" in schema["properties"] and isinstance(reason, str):
            args["reason"] = reason[:schema["properties"]["reason"].get("maxLength", 300)]
        # Unknown argument names come from the model; name the first few (a bad call can carry thousands) and count the rest.
        extra = [key[:70] for key in raw if key not in schema["properties"] and key != "reason"]
        warnings = [f"已忽略参数 {key}" for key in extra[:20]]
        if len(extra) > 20:
            warnings.append(f"其余忽略参数共 {len(extra) - 20} 项")
        with activity.tool_call(request.state.patient):
            result = await run_handler(request, name, args, spec, reason)
        if isinstance(result, dict) and result.get("duplicate"):
            if name == "reminder_set":
                data = result["data"]
                if "created_at" not in data:
                    row = db.connect().execute(
                        "SELECT created_at FROM reminders WHERE patient=? AND id=?",
                        (request.state.patient, data.get("id")),
                    ).fetchone()
                    if row:
                        data["created_at"] = row["created_at"]
                result["say"] = "这个提醒已经设过了，不用再设。"
            elif name == "mem_remember":
                stage = result.get("data", {}).get("save_stage")
                if stage == "saving":
                    result["say"] = "正在记。"
                elif stage == "local_accepted":
                    result["say"] = "之前记过了。"
                elif stage == "platform_readable":
                    result["say"] = "这句话已记过。"
            elif name == "booking_submit":
                result["say"] = "这个已经约好了，不用再约。"
            elif name == "booking_propose":
                from ..hospital import bookings

                proposal = bookings.proposal(request.state.patient, result["data"]["proposal_id"])
                result["data"]["items"] = proposal["items"]
                status = proposal["status"]
                if status == "held":
                    result["say"] = "卡片还在，点同意就约上。"
                else:
                    result.pop("card", None)
                    result.pop("cards", None)
                    result["data"].update(status=status, booking_ids=proposal["booking_ids"])
                    result["say"] = {"declined": "好，那先不约了。", "expired": "刚才留的号过时了，要约的话我再帮你找。",
                                     "submitted": "这个已经约好了，不用再约。"}[status]
        stamp = datetime.fromisoformat(result["as_of"]) if name in overview.HANDLERS else None
        body = _envelope(result, warnings, stamp=stamp)
        _json(body)
    except ledger.RuleError as exc:
        result = {"error": exc.error}
        if name == "mem_remember" and exc.error.get("stage") == "unavailable":
            result["say"] = "这次不确定记上没有，等会儿再说一次吧。"
        elif exc.error.get("stage") in {"unknown", "unavailable"} or exc.error.get("closed_reason"):
            result["say"] = exc.message
        elif exc.error["code"].startswith("confirm_"):
            result["say"] = confirmations.PROMPT
        body = _envelope(result, warnings)
    except (Unavailable, NotImplementedError):
        body = _envelope({"error": {"code": "unavailable", "message": "这个暂时用不了。", "retry": True}}, warnings)
    except Exception:
        log.exception("tool handler failed")
        body = _envelope({"error": {"code": "internal", "message": "没办成，等会儿再试。", "retry": False}}, warnings)
    _record(request, name if isinstance(name, str) else "", req, reason, body["ok"], started)
    return {"content": [{"type": "text", "text": _json(model_text(name, body))}], "structuredContent": body,
            "isError": not body["ok"]}


def model_text(name, body):
    """The copy of a result the model reads. The course map leaves out its curves, recorded series and page actions."""
    if name == "course_map":
        from ..course_map import model_view
        return model_view(body)
    return _without_model_metadata(body) if name in {"status_read", "forecast", "peers_compare", "baseline", "sched_rollout"} else body


def _reject_constant(value):
    raise ValueError(value)


def _rpc_error(rid, code, message, status=200):
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}},
                        status, headers=PRIVATE)


@device_required
async def mcp(request):
    incoming = bytearray()
    async for chunk in request.stream():
        if len(incoming) + len(chunk) > MAX_REQUEST:
            return _rpc_error(None, -32600, "请求内容最多 2 MB", 413)
        incoming.extend(chunk)
    try:
        data = json.loads(incoming, parse_constant=_reject_constant)
    except (ValueError, UnicodeError):
        return _rpc_error(None, -32700, "JSON 格式有误", 400)
    if not isinstance(data, dict) or data.get("jsonrpc") != "2.0" or not isinstance(data.get("method"), str):
        return _rpc_error(None, -32600, "请求格式有误", 400)
    rid, method = data.get("id"), data["method"]
    if rid is not None and type(rid) not in (str, int):
        return _rpc_error(None, -32600, "请求编号格式有误", 400)
    if "id" not in data:
        return Response(status_code=202, headers=PRIVATE)
    params = data.get("params", {})
    if not isinstance(params, dict):
        return _rpc_error(rid, -32602, "参数格式有误")
    if method == "initialize":
        version = params.get("protocolVersion")
        result = {"protocolVersion": version if version in VERSIONS else VERSIONS[-1],
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "superline", "version": "0.1.0"}}
    elif request.headers.get("MCP-Protocol-Version", VERSIONS[0]) not in VERSIONS:
        return _rpc_error(rid, -32600, "协议版本不受支持", 400)
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": catalogue(request.state.patient)}
    elif method == "tools/call":
        result = await call_tool(request, params)
    else:
        return _rpc_error(rid, -32601, "找不到该方法")
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": result}, headers=PRIVATE)


def routes():
    _import_extensions()
    return [Route("/mcp", mcp, methods=["POST"])]
