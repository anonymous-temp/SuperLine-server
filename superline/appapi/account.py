"""Open enrollment and account maintenance for installation credentials."""
import asyncio
import json

from .. import account_deletion, auth, installations
from .audit import AuditRoute as Route
from .auth import respond

MAX_BODY = 1024


def _token(request):
    return installations.bearer(request.headers.get("authorization"))


def _unauthorized():
    return respond({"reason": "invalid_installation"}, 401, headers={"WWW-Authenticate": "Bearer"})


def _run(operation, *args, **kwargs):
    try:
        payload, status = operation(*args, **kwargs)
    except installations.RecoveryUnavailable:
        payload, status = {"reason": "recovery_unavailable", "error": "恢复码服务暂时不可用，请稍后再试。"}, 503
    return _result(payload, status)


def _result(payload, status):
    retry = payload.get("retry_after")
    return respond(payload, status, headers={"Retry-After": str(retry)} if retry else None)


async def _data(request):
    raw = bytearray()
    try:
        async for chunk in request.stream():
            if len(raw) + len(chunk) > MAX_BODY:
                return {}
            raw.extend(chunk)
        value = json.loads(raw)
    except (UnicodeError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _source(request):
    # Uvicorn accepts forwarded addresses only from the configured reverse proxy.
    return request.client.host if request.client else ""


async def enroll(request):
    token = _token(request)
    if token is None:
        return _unauthorized()
    legacy = auth.static_device_patients()
    return _run(installations.enroll, token, _source(request), legacy)


async def code(request):
    token = _token(request)
    if token is None:
        return _unauthorized()
    return _run(installations.recovery_code, token, rotate=request.method == "POST")


async def recover(request):
    token = _token(request)
    if token is None:
        return _unauthorized()
    code = (await _data(request)).get("recovery_code")
    return _run(installations.recover, token, _source(request), code if isinstance(code, str) else "")


async def delete(request):
    token = _token(request)
    if token is None:
        return _unauthorized()
    if (await _data(request)).get("confirm") is not True:
        return respond({"reason": "confirmation_required"}, 400) if installations.resolve(token) else _unauthorized()
    status, task = account_deletion.request_deletion(token)
    if status == "invalid":
        return _unauthorized()
    if task:
        done, _ = await asyncio.wait({task}, timeout=3)
        if done and not task.cancelled() and task.exception() is None and task.result():
            status = "deleted"
    return respond({"status": status}, 200 if status == "deleted" else 202)


def routes():
    return [
        Route("/app/v1/enroll", enroll, methods=["POST"]),
        Route("/app/v1/account/recovery-code", code, methods=["GET", "POST"]),
        Route("/app/v1/recover", recover, methods=["POST"]),
        Route("/app/v1/account/delete", delete, methods=["POST"]),
    ]
