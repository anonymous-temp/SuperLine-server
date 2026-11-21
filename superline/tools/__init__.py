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

from .. import clock, db, ids, ledger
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
ATOMIC = {"ledger_add", "ledger_correct", "checkin", "scale_submit",
          "booking_propose", "booking_submit", "reminder_set"}
VERSIONS = ("2025-03-26", "2025-06-18")
MAX_RESULT = 3500
MAX_REQUEST = 2 * 1024 * 1024
RESULT_FIELDS = {"ok", "data", "say", "card", "cards", "warnings", "duplicate", "error", "as_of"}


def register(name, handler):
    registry.register(name, lambda ctx, args: handler(ctx.patient, args))
    return handler


def init():
    conn = db.connect()
    if "reason" not in {row["name"] for row in conn.execute("PRAGMA table_info(tool_calls)")}:
        conn.execute("ALTER TABLE tool_calls ADD COLUMN reason TEXT")


def _import_extensions():
    from . import memory, news, trials
    for group in (records, care, schedule, knowledge, overview):
        for name, handler in group.HANDLERS.items():
            register(name, handler)
    for group in (memory, news, trials):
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


def _fit(value, budget):
    """Fit a JSON subtree, preserving ordered object keys and list prefixes."""
    if len(_json(value)) <= budget:
        return value
    if isinstance(value, dict):
        result, remaining = {}, budget - 2
        for key, item in value.items():
            overhead = len(_json(key)) + 1 + bool(result)
            if remaining - overhead < 2:
                continue
            kept = _fit(item, remaining - overhead)
            size = len(_json(kept))
            if size + overhead <= remaining:
                result[key] = kept
                remaining -= size + overhead
        return result
    if isinstance(value, list):
        result, remaining = [], budget - 2
        for item in value:
            available = remaining - bool(result)
            size = len(_json(item))
            if size > available:
                if not result and available >= 2:
                    kept = _fit(item, available)
                    if len(_json(kept)) <= available:
                        result.append(kept)
                break
            remaining = available - size
            result.append(item)
        return result
    if isinstance(value, str):
        low, high = 0, min(len(value), budget)
        while low < high:
            mid = (low + high + 1) // 2
            if len(_json(value[:mid] + "…")) <= budget:
                low = mid
            else:
                high = mid - 1
        return value[:low] + "…" if budget >= 3 else ""
    return None


def _truncate(body):
    if len(_json(body)) <= MAX_RESULT:
        return
    data = body.get("data", {})
    if not isinstance(data, dict):
        data = {"value": data}
    outside = {key: value for key, value in body.items() if key != "data"}
    if "error" in outside:
        error = outside["error"]
        outside["error"] = {**error, "message": error["message"][:230]}
        if "allowed" in error:
            outside["error"]["allowed"] = _fit(error["allowed"], 1200)
        if isinstance(error.get("point"), str):
            outside["error"]["point"] = error["point"][:80]
    if isinstance(outside.get("say"), str):
        outside["say"] = _fit(outside["say"], 350)
    outside["warnings"] = _fit(outside.get("warnings", []), 700)
    outside["data"] = {"truncated": True}
    room = MAX_RESULT - len(_json(outside)) - 1
    outside["data"].update(_fit({k: v for k, v in data.items() if k != "truncated"}, max(2, room)))
    body.clear()
    body.update(outside)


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
    body["warnings"] = [item[:130] for item in [*warnings, *offered] if isinstance(item, str)][:10]
    _truncate(body)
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
        schema = spec["inputSchema"]
        args = {key: value for key, value in raw.items() if key in schema["properties"] and key != "reason"}
        if "reason" in schema["properties"] and isinstance(reason, str):
            args["reason"] = reason[:schema["properties"]["reason"].get("maxLength", 300)]
        extra = [key[:70] for key in raw if key not in schema["properties"] and key != "reason"]
        warnings = [f"已忽略参数 {key}" for key in extra[:9]]
        if len(extra) > 9:
            warnings.append(f"其余忽略参数共 {len(extra) - 9} 项")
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
                    result["say"] = "已收到过这条保存请求，当时仍在保存。"
                elif stage == "local_accepted":
                    result["say"] = "已接收过这条记忆，请查看同步结果。"
                elif stage == "platform_readable":
                    result["say"] = "这句话已记过。"
            elif name == "booking_submit":
                result["say"] = "这份预约已提交过，请查看已有预约。"
            elif name == "booking_propose":
                from ..hospital import bookings

                proposal = bookings.proposal(request.state.patient, result["data"]["proposal_id"])
                result["data"]["items"] = proposal["items"]
                status = proposal["status"]
                if status == "held":
                    result["say"] = "已有这份预约方案，仍在等待您确认。"
                else:
                    result.pop("card", None)
                    result.pop("cards", None)
                    result["data"].update(status=status, booking_ids=proposal["booking_ids"])
                    result["say"] = {"declined": "好，那先不约了。", "expired": "这份预约方案已过期。",
                                     "submitted": "这份预约已提交过，请查看已有预约。"}[status]
        stamp = datetime.fromisoformat(result["as_of"]) if name in overview.HANDLERS else None
        body = _envelope(result, warnings, stamp=stamp)
        _json(body)
    except ledger.RuleError as exc:
        result = {"error": exc.error}
        if name == "mem_remember" and exc.error.get("stage") == "unavailable":
            result["say"] = "记忆服务暂时不可用，这次还无法确认保存结果。"
        elif exc.error.get("stage") in {"unknown", "unavailable"} or exc.error.get("closed_reason"):
            result["say"] = exc.message
        elif exc.error["code"].startswith("confirm_"):
            result["say"] = confirmations.PROMPT
        body = _envelope(result, warnings)
    except (Unavailable, NotImplementedError):
        body = _envelope({"error": {"code": "unavailable", "message": "现在取不到这项功能", "retry": True}}, warnings)
    except Exception:
        log.exception("tool handler failed")
        body = _envelope({"error": {"code": "internal", "message": "服务暂时无法完成请求", "retry": False}}, warnings)
    _record(request, name if isinstance(name, str) else "", req, reason, body["ok"], started)
    return {"content": [{"type": "text", "text": _json(body)}], "structuredContent": body, "isError": not body["ok"]}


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
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "Super-Line", "version": "0.1.0"}}
    elif request.headers.get("MCP-Protocol-Version", VERSIONS[0]) not in VERSIONS:
        return _rpc_error(rid, -32600, "协议版本不受支持", 400)
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": CATALOGUE}
    elif method == "tools/call":
        result = await call_tool(request, params)
    else:
        return _rpc_error(rid, -32601, "找不到该方法")
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": result}, headers=PRIVATE)


def routes():
    _import_extensions()
    return [Route("/mcp", mcp, methods=["POST"])]
