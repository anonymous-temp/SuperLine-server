"""Device, operator, and signed patient-page credentials."""
import base64
import functools
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

from starlette.responses import JSONResponse, RedirectResponse

from .. import clock, ids
from ..config import CONFIG

PAGES = {"trajectory": "我的轨迹", "memory": "我的记忆", "foryou": "给你看看"}
PAGE_TTL = 12 * 3600
PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def respond(data=None, status=200, *, headers=None):
    stamp = clock.now()
    return JSONResponse({**(data or {}), "server_time": clock.iso(stamp), "today": stamp.date().isoformat()},
                        status_code=status, headers={**PRIVATE, **(headers or {})})


def devices():
    try:
        values = json.loads(CONFIG.secret("devices.json") or "{}")
    except (OSError, ValueError):
        return {}
    if not isinstance(values, dict):
        return {}
    return {token: pid for token, pid in values.items()
            if token and isinstance(pid, str) and ids.PATIENT_RE.fullmatch(pid)}


def device(request):
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None, None
    patient = devices().get(token)
    return (patient, token) if patient else (None, None)


def device_required(endpoint):
    @functools.wraps(endpoint)
    async def authenticated(request):
        patient, token = device(request)
        if not patient:
            return respond({"error": "设备凭证无效"}, 401, headers={"WWW-Authenticate": "Bearer"})
        request.state.patient = patient
        request.state.device_token = token
        return await endpoint(request)
    return authenticated


def operator(request):
    try:
        expected = CONFIG.secret("operator.token")
    except OSError:
        expected = None
    if not expected:
        return None, False
    query = request.query_params.get("k", "")
    if hmac.compare_digest(query.encode(), expected.encode()):
        return expected, True
    cookie = request.cookies.get("sl_op", "")
    return (expected, False) if hmac.compare_digest(cookie.encode(), expected.encode()) else (None, False)


def with_operator_cookie(request, response, fresh, *, redirect=False):
    if fresh:
        if redirect:
            params = [(k, v) for k, v in request.query_params.multi_items() if k != "k"]
            target = request.url.path + ("?" + urlencode(params) if params else "")
            response = RedirectResponse(target, status_code=303, headers=PRIVATE)
        response.set_cookie("sl_op", request.query_params["k"], httponly=True, samesite="strict",
                            secure=request.url.scheme == "https")
    return response


def operator_required(endpoint):
    @functools.wraps(endpoint)
    async def authenticated(request):
        token, fresh = operator(request)
        if not token:
            return respond({"error": "请先登录运维台"}, 401)
        return with_operator_cookie(request, await endpoint(request), fresh)
    return authenticated


def _signature(secret, payload):
    digest = hmac.digest(secret.encode(), payload.encode(), hashlib.sha256)
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def mint_page_token(patient, token):
    payload = f"{patient}.{int(time.time()) + PAGE_TTL}"
    return f"{payload}.{_signature(token, payload)}"


def verify_page_token(signed):
    if not signed or len(signed) > 120:
        return None
    patient, _, remainder = signed.partition(".")
    expires, _, signature = remainder.partition(".")
    if not ids.PATIENT_RE.fullmatch(patient) or not expires.isascii() or not expires.isdecimal() or int(expires) <= time.time():
        return None
    for device_token, owner in devices().items():
        if owner == patient and hmac.compare_digest(signature.encode(), _signature(device_token, f"{patient}.{expires}").encode()):
            return patient
    return None


def page_patient(request):
    """Resolve either the page-link credential or the scoped page cookie."""
    signed = request.query_params.get("t")
    return verify_page_token(signed or request.cookies.get("sl_page"))


def page_required(endpoint):
    @functools.wraps(endpoint)
    async def authenticated(request):
        patient = page_patient(request)
        if patient is None:
            return respond({"error": "请从 Super-Line 打开这个页面"}, 401)
        request.state.patient = patient
        response = await endpoint(request)
        signed = request.query_params.get("t")
        if signed:
            response.set_cookie("sl_page", signed, max_age=PAGE_TTL, path="/m", httponly=True,
                                samesite="strict", secure=request.url.scheme == "https")
        return response
    return authenticated
