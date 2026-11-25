"""Device, operator, and signed patient-page credentials."""
import functools
from urllib.parse import urlencode

from starlette.responses import JSONResponse, RedirectResponse

from .. import auth, clock

PAGES = {"trajectory": "我的轨迹", "memory": "我的记忆", "foryou": "与你相关"}
PAGE_TTL = auth.PAGE_TTL_S
PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def respond(data=None, status=200, *, headers=None, stamp=None):
    stamp = stamp if stamp is not None else clock.real.now()
    return JSONResponse({**(data or {}), "server_time": clock.iso(stamp), "today": stamp.date().isoformat()},
                        status_code=status, headers={**PRIVATE, **(headers or {})})


def device_required(endpoint):
    @functools.wraps(endpoint)
    async def authenticated(request):
        header = request.headers.get("authorization", "")
        patient = auth.device_patient(header)
        if not patient:
            return respond({"error": "设备凭证无效"}, 401, headers={"WWW-Authenticate": "Bearer"})
        request.state.patient = patient
        request.state.device_token = header.partition(" ")[2]
        return await endpoint(request)
    return authenticated


def operator(request):
    return auth.operator_ok(request), bool(request.query_params.get("k"))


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


def page_required(endpoint):
    @functools.wraps(endpoint)
    async def authenticated(request):
        patient = auth.page_patient(request)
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
