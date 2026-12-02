"""Device-authenticated OpenAI wire protocol forwarding to DeepSeek."""
import asyncio
import json
import re
import time

import httpx
from starlette.responses import JSONResponse, Response, StreamingResponse

from .. import clock, db
from ..appapi.audit import AuditRoute as Route
from ..appapi import audit
from ..appapi.auth import PRIVATE, device_required, operator_required, respond
from ..config import CONFIG
from . import budget, policy

UPSTREAM = "https://api.deepseek.com/v1/chat/completions"
# DeepSeek's window is 1,000,000 tokens. A full window of Chinese text JSON-escaped by the client (\uXXXX, six bytes
# a character) is about 8 MiB, so 16 MiB admits any request the upstream itself accepts and still bounds memory.
MAX_BODY = 16 * 1024 * 1024
# A prefill of a near-full window can take minutes before the first byte; the read timeout is per chunk.
READ_TIMEOUT_S = 600
MODEL = CONFIG.managed_model
CONFIRM_TOKEN = re.compile(rb"cfm_[A-Za-z0-9_-]{32}")
ERROR_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
ERROR_BODY_MAX = 16 * 1024
ERROR_READ_TIMEOUT = 1.0
BUDGET_CODE = "daily_budget_exhausted"
BUDGET_MESSAGE = "今天的使用额度已用完，明天会自动恢复。"
transport = None


def init():
    budget.init()


def _tokens(data):
    if not isinstance(data, dict):
        return None, None, None
    details = data.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    def count(value):
        return value if type(value) is int and 0 <= value <= budget.CONTEXT else None

    cached = count(cached)
    if cached is None:
        cached = count(data.get("prompt_cache_hit_tokens"))
    return count(data.get("prompt_tokens")), count(data.get("completion_tokens")), cached


def _record(model, start, status, usage, **error_fields):
    ms = round((time.monotonic() - start) * 1000, 2)
    prompt, completion, cached = _tokens(usage)
    now = clock.real.iso()
    fields = {"model": model, "prompt_tokens": prompt, "completion_tokens": completion,
              "cached_tokens": cached, "ms": ms, "status": status, "sim_time": now}
    db.connect().execute(
        "INSERT INTO model_calls(model,prompt_tokens,completion_tokens,cached_tokens,ms,status,wall_ms,sim_time) VALUES(?,?,?,?,?,?,?,?)",
        (model, prompt, completion, cached, ms, status, int(time.time() * 1000), now),
    )
    audit.record("model_call", **fields, **error_fields)


async def _error_fields(upstream, key):
    try:
        body = bytearray()
        async with asyncio.timeout(ERROR_READ_TIMEOUT):
            async for chunk in upstream.aiter_bytes():
                if len(body) + len(chunk) > ERROR_BODY_MAX:
                    return {}
                body.extend(chunk)
        error = json.loads(body)
    except (TimeoutError, httpx.HTTPError, ValueError, RecursionError):
        return {}
    error = error.get("error") if isinstance(error, dict) else None
    if not isinstance(error, dict):
        return {}
    fields = {}
    for name in ("type", "code"):
        value = error.get(name)
        identifier = str(value) if type(value) is int else value
        if (isinstance(identifier, str) and ERROR_IDENTIFIER.fullmatch(identifier) and key not in identifier
                and not identifier.startswith(("sk-", "cfm_"))):
            fields[f"error_{name}"] = value
    return fields


class SSEUsage:
    MAX_LINE = 512 * 1024

    def __init__(self):
        self.pending = b""
        self.fields = []
        self.size = 0
        self.dropping = False
        self.usage = None

    def feed(self, block):
        lines = (self.pending + block).split(b"\n")
        self.pending = lines.pop()
        for line in lines:
            line = line.rstrip(b"\r")
            if not line:
                self.finish_event()
            elif line.startswith(b"data:") and not self.dropping:
                self.size += len(line)
                if self.size <= self.MAX_LINE:
                    self.fields.append(line[5:].lstrip(b" "))
                else:
                    self.fields.clear()
                    self.dropping = True
        if len(self.pending) > self.MAX_LINE:
            self.pending = b""
            self.dropping = True

    def finish_event(self):
        if self.fields and not self.dropping:
            try:
                obj = json.loads(b"\n".join(self.fields))
            except (ValueError, UnicodeError):
                obj = {}
            if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
                self.usage = obj["usage"]
        self.fields.clear()
        self.size = 0
        self.dropping = False

    def finish(self):
        self.feed(b"\n\n")
        return self.usage


def _proxy_headers(response):
    headers = {**PRIVATE, "X-Superline-Time": clock.real.iso(), "X-Superline-Today": clock.real.today().isoformat()}
    for header in ("Content-Type", "Retry-After", "X-Request-Id"):
        if header in response.headers:
            headers[header] = response.headers[header]
    return headers


def _error(message, status):
    return respond({"error": {"message": message, "type": "invalid_request_error" if status < 500 else "api_error"}}, status)


@device_required
async def models(request):
    return respond({"object": "list", "data": [{"id": MODEL, "object": "model", "created": 0, "owned_by": "deepseek"}]})


@device_required
async def chat(request):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY:
            return _error("请求内容最多 16 MB", 413)
        body.extend(chunk)
    try:
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ValueError
        if data.get("model", MODEL) not in (MODEL, "deepseek-chat"):
            return _error("请选择受支持的模型", 400)
        data["model"] = MODEL
        if chosen := policy.effort(request.state.patient, data):
            data["reasoning_effort"] = chosen
        stream = data.get("stream", False)
        if type(stream) is not bool:
            raise ValueError
        if stream:
            options = data.get("stream_options") or {}
            if not isinstance(options, dict):
                raise ValueError
            data["stream_options"] = {**options, "include_usage": True}
        payload = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        payload = CONFIRM_TOKEN.sub(b"[redacted]", payload)
    except (ValueError, UnicodeError):
        return _error("请求格式有误", 400)

    try:
        key = CONFIG.secret("deepseek.key")
    except OSError:
        key = None
    if not key:
        return _error("现在取不到模型服务", 503)
    requested = budget.completion_cap(data)
    explicit = data.get("max_tokens")
    invalid_limit = explicit is not None and (type(explicit) is not int or not 1 <= explicit <= budget.MAX_OUTPUT)
    estimate = budget.CONTEXT if invalid_limit else budget.estimate(data, len(payload))
    reservation = budget.reserve(request.state.patient, estimate, requested)
    if reservation is None:
        return JSONResponse({"error": {"code": BUDGET_CODE, "message": BUDGET_MESSAGE}}, 429, headers=PRIVATE)
    if reservation.output_cap < requested:
        data["max_tokens"] = reservation.output_cap
        payload = CONFIRM_TOKEN.sub(b"[redacted]", json.dumps(data, ensure_ascii=False, allow_nan=False).encode())
    return await _forward(payload, key, stream, reservation)


def _settle(reservation, model, started, status, usage, may_have_billed, **error_fields):
    prompt, completion, cached = _tokens(usage)
    reservation.settle(prompt, completion, cached, may_have_billed=may_have_billed)
    _record(model, started, status, usage, **error_fields)


async def _forward(payload, key, stream, reservation):
    started = time.monotonic()
    client = httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(READ_TIMEOUT_S, connect=10))
    usage_data, status, error_fields = None, 502, {}
    upstream = None
    may_have_billed = handed_off = False
    try:
        outbound = client.build_request("POST", UPSTREAM, content=payload,
                                        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                                                 "Accept": "text/event-stream" if stream else "application/json"})
        may_have_billed = True
        upstream = await client.send(outbound, stream=True)
        status = upstream.status_code
        may_have_billed = upstream.is_success or status >= 500
        if status >= 400:
            error_fields = await _error_fields(upstream, key)
            message = "模型服务请求过多，请稍后再试" if status == 429 else "现在取不到模型服务，请稍后再试"
            response = _error(message, status)
            retry_after = upstream.headers.get("Retry-After", "")
            if re.fullmatch(r"[0-9]{1,8}", retry_after):
                response.headers["Retry-After"] = retry_after
            return response
        headers = _proxy_headers(upstream)
        if stream and upstream.is_success:
            response = ModelStream(client, upstream, started, reservation, headers)
            handed_off = True
            return response
        result = await upstream.aread()
        if upstream.is_success:
            try:
                parsed = json.loads(result)
                if isinstance(parsed, dict):
                    usage_data = parsed.get("usage")
            except (ValueError, RecursionError):
                pass
        return Response(result, status, headers=headers)
    except httpx.HTTPError:
        status = 502
        return _error("现在取不到模型服务", 502)
    finally:
        if not handed_off:
            try:
                await _close(client, upstream)
            finally:
                _settle(reservation, MODEL, started, status, usage_data, may_have_billed, **error_fields)


async def _close(client, upstream):
    try:
        if upstream is not None:
            await upstream.aclose()
    finally:
        await client.aclose()


class ModelStream(StreamingResponse):
    def __init__(self, client, upstream, started, reservation, headers):
        self.client = client
        self.upstream = upstream
        self.started = started
        self.reservation = reservation
        self.parser = SSEUsage()
        self.upstream_status = upstream.status_code
        super().__init__(self._relay(), upstream.status_code, headers=headers)

    async def _relay(self):
        try:
            async for chunk in self.upstream.aiter_bytes():
                self.parser.feed(chunk)
                yield chunk
        except httpx.HTTPError:
            self.upstream_status = 502

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                await _close(self.client, self.upstream)
            finally:
                _settle(self.reservation, MODEL, self.started, self.upstream_status, self.parser.finish(), True)


def usage():
    sql = """SELECT coalesce(substr(sim_time,1,10), date(wall_ms/1000,'unixepoch','+8 hours')) AS date,
                    model, count(*) AS calls, coalesce(sum(prompt_tokens),0) AS prompt_tokens,
                    coalesce(sum(completion_tokens),0) AS completion_tokens, coalesce(sum(cached_tokens),0) AS cached_tokens
             FROM model_calls GROUP BY date,model ORDER BY date DESC,model"""
    return [dict(row) for row in db.connect().execute(sql)]


@operator_required
async def usage_route(request):
    return respond({"usage": usage(), "today_budget": budget.today()})


def routes():
    from . import relays

    return [Route("/v1/models", models), Route("/v1/chat/completions", chat, methods=["POST"]),
            Route("/api/v1/usage", usage_route), *relays.routes()]
