"""Device-authenticated relays the phone's own clients speak to, each answered by DeepSeek with this server's key.

- `POST /v1/tools/search` has DeepSeek's own shape, so the app's stock DeepSeek search client works against this
  server with the device token as its key.
- `POST /v1/audio/speech` has the OpenAI Speech shape (`model`, `input`, `voice`, `response_format`), which the
  app's stock speech client speaks; `pcm` is 24 kHz 16-bit mono on both sides.
Nothing of a request's content is logged: the audit line keeps the kind, the size and how it ended.
"""
import json
import time

from starlette.responses import StreamingResponse

from ..appapi import audit
from ..appapi.audit import AuditRoute as Route
from ..appapi.auth import PRIVATE, device_required, respond
from ..integrations import deepseek_tools
from ..integrations.base import Unavailable

MAX_BODY = 64 * 1024
STATUS = {"rate_limited": 429, "timeout": 504, "refused": 502, "upstream": 502}
MEDIA = {"pcm": "audio/pcm", "wav": "audio/wav"}
DEFAULT_COUNT = 10


def _error(message, status):
    return respond({"error": {"message": message, "type": "invalid_request_error" if status < 500 else "api_error"}}, status)


def _refusal(exc):
    reason = exc.reason if isinstance(exc, deepseek_tools.Refused) else "upstream"
    message = {"rate_limited": "查的人有点多，等会儿再试。", "timeout": "等得太久没结果，等会儿再试。"}.get(reason, "这项服务暂时用不了。")
    return reason, _error(message, STATUS[reason])


async def _body(request):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY:
            return None
        body.extend(chunk)
    try:
        data = json.loads(body)
    except (ValueError, UnicodeError):
        return None
    return data if isinstance(data, dict) else None


@device_required
async def search(request):
    data = await _body(request)
    query = data.get("query") if data else None
    count = data.get("count", DEFAULT_COUNT) if data else None
    if (not isinstance(query, str) or not 0 < len(query.strip()) <= deepseek_tools.SEARCH_MAX_QUERY
            or type(count) is not int or not 1 <= count <= deepseek_tools.SEARCH_MAX_COUNT):
        return _error(f"搜索内容要在 1 到 {deepseek_tools.SEARCH_MAX_QUERY} 个字之间", 400)
    began = time.monotonic()
    try:
        rows = await deepseek_tools.search_raw(query.strip(), count)
    except Unavailable as exc:
        reason, reply = _refusal(exc)
        audit.record("web_search", outcome=reason, ms=round((time.monotonic() - began) * 1000, 2))
        return reply
    audit.record("web_search", outcome="ok", results=len(rows), ms=round((time.monotonic() - began) * 1000, 2))
    return respond({"results": rows})


@device_required
async def speech(request):
    data = await _body(request)
    text = data.get("input") if data else None
    voice = (data.get("voice") or deepseek_tools.VOICES[0]) if data else None
    fmt = (data.get("response_format") or "pcm") if data else None
    if not isinstance(text, str) or not 0 < len(text.strip()) <= deepseek_tools.TTS_MAX_TEXT:
        return _error(f"朗读内容要在 1 到 {deepseek_tools.TTS_MAX_TEXT} 个字之间", 400)
    if voice not in deepseek_tools.VOICES or fmt not in MEDIA:
        return _error("不支持这个音色或格式", 400)
    began = time.monotonic()
    chunks = deepseek_tools.speak(text.strip(), voice, fmt)
    try:
        first = await anext(chunks)
    except StopAsyncIteration:
        audit.record("voice_speech", outcome="empty", chars=len(text))
        return _error("这次没有合成出声音，再试一次。", 502)
    except Unavailable as exc:
        reason, reply = _refusal(exc)
        audit.record("voice_speech", outcome=reason, chars=len(text))
        return reply
    audit.record("voice_speech", outcome="ok", chars=len(text), first_ms=round((time.monotonic() - began) * 1000, 2))

    async def audio():
        # A stream DeepSeek cuts short is a failure: the exception closes the connection, so the phone does not
        # take half a sentence for a whole one.
        yield first
        async for chunk in chunks:
            yield chunk

    # The app's speech client streams raw PCM only when the reply says what it is: 24 kHz, one channel.
    shape = {"X-Audio-Sample-Rate": "24000", "X-Audio-Channels": "1"} if fmt == "pcm" else {}
    return StreamingResponse(audio(), media_type=MEDIA[fmt], headers={**PRIVATE, **shape})


def routes():
    return [Route("/v1/tools/search", search, methods=["POST"]), Route("/v1/audio/speech", speech, methods=["POST"])]
