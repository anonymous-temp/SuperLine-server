"""DeepSeek's tool APIs, asked with this server's own key (owner 2026-12-02: 网页、语音都走 DeepSeek).

The phone never holds the key: it names a query, a page, or sends its audio, and this server asks DeepSeek.

The wire as recorded from the live API on 2026-12-02 (guides under api-docs.deepseek.com/zh-cn/guides/):
- `POST /v1/tools/search` `{query: 1-128 characters, count: 1-50, need_content: false}` answers
  `{results: [{title, url, site_name, date, authority, snippet, summary, ...}]}` in about half a second.
- `POST /v1/tools/fetch` `{url}` answers `{title, content}`: the page as Markdown with every ASCII punctuation mark
  backslash-escaped. DeepSeek gives up on a page with a 504 after 30 s.
- `POST /v1/tools/asr` takes one whole utterance as multipart `file` (16-bit PCM WAV, at most 120 s and 8 MiB) and
  answers `{text, duration_ms}`; about one second for a five-second sentence. No streaming.
- `POST /v1/tools/tts` `{text, voice_id: stella|tide, format: wav|pcm}` streams the audio back; `pcm` is 24 kHz,
  16-bit, mono. First audio after about two seconds.
Errors are `{error: {message, type, code}}`; no message of DeepSeek's is passed on, only what its status means.
"""
import asyncio
import io
import re
import uuid
import wave
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx

from ..config import CONFIG
from .base import Unavailable

BASE = "https://api.deepseek.com"
SEARCH_PATH, FETCH_PATH, ASR_PATH, TTS_PATH = "/v1/tools/search", "/v1/tools/fetch", "/v1/tools/asr", "/v1/tools/tts"
SEARCH_MAX_QUERY = 128
SEARCH_MAX_COUNT = 50
FETCH_MAX_URL = 8192
ASR_MAX_SECONDS = 120
ASR_MAX_BYTES = 8 * 1024 * 1024
TTS_MAX_TEXT = 5000  # DeepSeek counts a Chinese character as two of its 10,000 billing characters
VOICES = ("stella", "tide")
SEARCH_TIMEOUT_S = 8.0
# DeepSeek's own deadline for a page is 30 s; a phone tool call should not hang that long.
FETCH_TIMEOUT_S = 20.0
ASR_TIMEOUT_S = 15.0
TTS_CONNECT_TIMEOUT_S = 10.0
BEIJING = timezone(timedelta(hours=8))
# CommonMark: a backslash before an ASCII punctuation mark is that mark. Fetch escapes every one of them.
ESCAPED_PUNCTUATION = re.compile(r"\\([!-/:-@\[-`{-~])")

transport = None


class Refused(Unavailable):
    """DeepSeek answered, and the answer was no. `reason` is one of rate_limited, timeout, refused, upstream."""

    def __init__(self, reason, status=0):
        super().__init__(f"deepseek tools: {reason} ({status})")
        self.reason, self.status = reason, status


def _key():
    try:
        key = CONFIG.secret("deepseek.key")
    except OSError:
        key = None
    if not key:
        raise Unavailable("deepseek tools: no key")
    return key


def _reason(status):
    if status == 429:
        return "rate_limited"
    if status in (408, 504):
        return "timeout"
    return "refused" if 400 <= status < 500 else "upstream"


async def _post(path, timeout, **kwargs):
    try:
        async with asyncio.timeout(timeout), httpx.AsyncClient(transport=transport, timeout=timeout) as client:
            reply = await client.post(BASE + path, headers={"Authorization": f"Bearer {_key()}"}, **kwargs)
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise Refused("timeout") from exc
    except httpx.HTTPError as exc:
        raise Refused("upstream") from exc
    if reply.status_code != 200:
        raise Refused(_reason(reply.status_code), reply.status_code)
    try:
        data = reply.json()
    except ValueError as exc:
        raise Refused("upstream", 200) from exc
    if not isinstance(data, dict):
        raise Refused("upstream", 200)
    return data


def result_day(value):
    """DeepSeek writes a day as its Beijing midnight in UTC (`2026-10-16T16:00:00+00:00` is the 17th)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    if at.tzinfo is None:
        return value[:10]
    return at.astimezone(BEIJING).date().isoformat()


async def search_raw(query, count):
    """DeepSeek's own answer, for the phone's native search client (it reads results[].title/url/snippet/summary)."""
    data = await _post(SEARCH_PATH, SEARCH_TIMEOUT_S, json={"query": query, "count": count, "need_content": False})
    rows = data.get("results")
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


async def search(query, count):
    """Rows a model reads: title, address, site, day and the page's lead."""
    rows = []
    for row in await search_raw(query, count):
        url, title = row.get("url"), row.get("title")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")) or not isinstance(title, str):
            continue
        lead = row.get("summary") if isinstance(row.get("summary"), str) and row["summary"].strip() else row.get("snippet")
        site = row.get("site_name")
        rows.append({"title": title.strip(), "url": url, "site": site.strip() if isinstance(site, str) and site.strip() else None,
                     "date": result_day(row.get("date")), "summary": lead.strip() if isinstance(lead, str) else ""})
    return rows


def valid_page(url):
    if not isinstance(url, str) or not 0 < len(url) <= FETCH_MAX_URL:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname) and parts.username is None and parts.password is None


async def fetch(url):
    data = await _post(FETCH_PATH, FETCH_TIMEOUT_S, json={"url": url})
    title, content = data.get("title"), data.get("content")
    return {"title": title.strip() if isinstance(title, str) else "",
            "text": ESCAPED_PUNCTUATION.sub(r"\1", content) if isinstance(content, str) else ""}


async def transcribe(pcm, rate=16000):
    """One utterance of 16-bit mono PCM to text. Longer than DeepSeek takes is the caller's to split."""
    if len(pcm) > ASR_MAX_SECONDS * rate * 2 or len(pcm) + 64 > ASR_MAX_BYTES:
        raise Refused("refused", 413)
    packed = io.BytesIO()
    with wave.open(packed, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(pcm)
    name = f"{uuid.uuid4().hex}.wav"
    data = await _post(ASR_PATH, ASR_TIMEOUT_S, files={"file": (name, packed.getvalue(), "audio/wav")})
    text = data.get("text")
    if not isinstance(text, str):
        raise Refused("upstream", 200)
    return text.strip()


async def speak(text, voice="stella", fmt="pcm"):
    """Audio chunks as DeepSeek produces them. A stream that ends early is a failure, never a short answer."""
    try:
        async with httpx.AsyncClient(transport=transport,
                                     timeout=httpx.Timeout(60, connect=TTS_CONNECT_TIMEOUT_S)) as client:
            async with client.stream("POST", BASE + TTS_PATH, headers={"Authorization": f"Bearer {_key()}"},
                                     json={"text": text, "voice_id": voice, "format": fmt}) as reply:
                if reply.status_code != 200:
                    raise Refused(_reason(reply.status_code), reply.status_code)
                async for chunk in reply.aiter_bytes():
                    if chunk:
                        yield chunk
    except httpx.TimeoutException as exc:
        raise Refused("timeout") from exc
    except httpx.HTTPError as exc:
        raise Refused("upstream") from exc
