"""Public world-model API (docs/contracts/05-forecast.md)."""

import json

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from superline import clock
from superline.appapi.auth import operator_required

from ._inputs import RequestError
from ._model import delay_seconds, metadata, prepare, stream, weekly_transition, weekly_transition_vec
from ._service import attribution, baseline, impact, peers, predict, predict_stream, state

__all__ = [
    "state", "predict", "predict_stream", "baseline", "peers", "impact", "attribution",
    "weekly_transition", "weekly_transition_vec", "routes",
]


def error_response(message: str, status: int):
    return JSONResponse({"error": message, **metadata(clock.now())}, status_code=status)


async def ndjson(forecast, now, delay):
    async for line in stream(forecast, now, delay):
        yield json.dumps(line, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"


def endpoint(handler):
    async def handle(request):
        try:
            body = await request.json()
        except ValueError:
            return error_response("请求正文必须为 JSON。", 400)
        if not isinstance(body, dict):
            return error_response("请求正文必须为 JSON 对象。", 400)
        try:
            if handler is predict and body.get("stream") is True:
                now = clock.now()
                forecast = await run_in_threadpool(prepare, body, now)
                response = StreamingResponse(ndjson(forecast, now, delay_seconds()), media_type="application/x-ndjson")
            else:
                response = JSONResponse(await run_in_threadpool(handler, body))
        except RequestError as exc:
            return error_response(str(exc), 400)
        return response

    return operator_required(handle)


def routes():
    return [
        Route(f"/wm/v1/{handler.__name__}", endpoint(handler), methods=["POST"], name=f"wm_{handler.__name__}")
        for handler in (state, predict, baseline, peers, impact, attribution)
    ]
