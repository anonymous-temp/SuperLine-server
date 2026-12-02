"""Open enrollment, sign-in by mobile number and account maintenance for installation credentials."""
import asyncio
import json

from .. import account_deletion, auth, installations, phone_login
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
    except phone_login.Unavailable:
        payload, status = phone_login.UNAVAILABLE, 503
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


async def login_methods(request):
    # Unauthenticated: the first-run page asks before the installation has an account.
    return respond(phone_login.methods(), headers={"Cache-Control": "no-cache"})


def _text(data, name):
    value = data.get(name)
    return value if isinstance(value, str) else ""


async def sms_send(request):
    token = _token(request)
    if token is None:
        return _unauthorized()
    phone = _text(await _data(request), "phone")
    try:
        payload, status = await phone_login.send(token, _source(request), phone)
    except phone_login.Unavailable:
        payload, status = phone_login.UNAVAILABLE, 503
    return _result(payload, status)


async def sms_verify(request):
    token = _token(request)
    if token is None:
        return _unauthorized()
    data = await _data(request)
    return _run(phone_login.verify, token, _source(request), _text(data, "phone"), _text(data, "code"),
                auth.static_device_patients())


async def phone(request):
    token = _token(request)
    if token is None:
        return _unauthorized()
    return _run(phone_login.account_phone, token)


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
        Route("/app/v1/auth/methods", login_methods),
        Route("/app/v1/auth/sms/send", sms_send, methods=["POST"]),
        Route("/app/v1/auth/sms/verify", sms_verify, methods=["POST"]),
        Route("/app/v1/account/phone", phone),
    ]
