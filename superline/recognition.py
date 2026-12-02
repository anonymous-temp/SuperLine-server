"""Relay enrolled devices to the operator's private speech service.

Live words while the person speaks come from the private service. The final text of an utterance is DeepSeek's
(owner 2026-12-02): the private model needs about twice the length of the speech on this host — eleven seconds for a
five-second sentence, and past the phone's 30 s wait for anything over fourteen — where DeepSeek answers in one.
`SUPERLINE_VOICE_FINAL=local` keeps the final text on the private service; a DeepSeek failure falls back to it.
"""
import array
import asyncio
import json
import logging
import os
from urllib.parse import urlsplit

import httpx
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocketDisconnect
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from . import auth
from .integrations import deepseek_tools
from .integrations.base import Unavailable

log = logging.getLogger("superline.recognition")
PREFIX = "/inputbase/voice-input"
LOCAL = "http://127.0.0.1:18454"
RATE = 16000
# Below this peak (of 32768) the private service also answers with no text: a recogniser asked about silence invents words.
SILENCE_PEAK = 4
active = set()


def cloud_final():
    return os.environ.get("SUPERLINE_VOICE_FINAL", "deepseek").strip().lower() != "local"


def _event_type(text):
    try:
        event = json.loads(text)
    except ValueError:
        return None
    return event.get("type") if isinstance(event, dict) else None


async def final_text(pcm):
    """The utterance's text from DeepSeek, or None when the private service should finish it instead."""
    if not pcm or len(pcm) % 2 or len(pcm) > deepseek_tools.ASR_MAX_SECONDS * RATE * 2:
        return None
    samples = array.array("h")
    samples.frombytes(bytes(pcm))
    if max(max(samples), -min(samples)) < SILENCE_PEAK:
        return ""
    try:
        return await deepseek_tools.transcribe(bytes(pcm), RATE)
    except Unavailable as exc:
        log.info("cloud final text unavailable, the private service finishes: %s", exc)
        return None


def finish_timeout_s():
    try:
        seconds = int(os.environ.get("SUPERLINE_VOICE_FINISH_TIMEOUT_S", "30"))
    except ValueError:
        return 30
    return seconds if 1 <= seconds <= 120 else 30


def service_base(name):
    value = os.environ.get(name, LOCAL).rstrip("/")
    url = urlsplit(value)
    if (not url.hostname or url.username is not None or url.query or url.fragment
            or not (url.scheme == "https" or url.scheme == "http" and url.hostname in {"127.0.0.1", "::1", "localhost"})):
        raise ValueError(f"{name} requires TLS or a loopback service")
    return value


async def health(request):
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=3) as client:
            response = await client.get(service_base("SUPERLINE_RECOGNITION_BASE") + PREFIX + "/health")
        ok = response.is_success and response.json().get("ok") is True
    except (httpx.HTTPError, ValueError, AttributeError):
        ok = False
    return JSONResponse({"ok": ok}, status_code=200 if ok else 503, headers={"Cache-Control": "no-store"})


async def realtime(ws):
    patient = auth.device_patient(ws.headers.get("authorization"))
    if patient is None or patient in active or len(active) >= 12:
        await ws.close()
        return
    active.add(patient)
    try:
        url = service_base("SUPERLINE_RECOGNITION_BASE").replace("http", "ws", 1) + PREFIX + "/realtime"
        async with asyncio.timeout(185), connect(url, proxy=None, open_timeout=5, close_timeout=2,
                                                 max_size=262144, compression=None) as peer:
            await ws.accept()

            session = None
            pcm = bytearray()
            cloud = cloud_final()

            async def from_device():
                total = 0
                idle_timeout = max(40, finish_timeout_s() + 5)
                while True:
                    event = await asyncio.wait_for(ws.receive(), idle_timeout)
                    if event["type"] == "websocket.disconnect":
                        return
                    audio = event.get("bytes")
                    data = audio if audio is not None else event["text"]
                    total += len(data)
                    if len(data) > 65536 or total > 6 * 1024 * 1024:
                        return
                    if audio is not None:
                        pcm.extend(audio)
                    elif cloud and session and _event_type(data) == "stop":
                        text = await final_text(pcm)
                        if text is not None:
                            await ws.send_text(json.dumps({"type": "insert.done", "session_id": session, "text": text},
                                                          ensure_ascii=False))
                            return
                    await peer.send(data)

            async def from_engine():
                nonlocal session
                async for frame in peer:
                    if isinstance(frame, str):
                        if session is None:
                            try:
                                found = json.loads(frame).get("session_id")
                            except (ValueError, AttributeError):
                                found = None
                            session = found if isinstance(found, str) and found else None
                        await ws.send_text(frame)
                    else:
                        await ws.send_bytes(frame)

            pumps = [asyncio.create_task(fn()) for fn in (from_device, from_engine)]
            try:
                done, _ = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in pumps:
                    task.cancel()
                await asyncio.gather(*pumps, return_exceptions=True)
    except (OSError, TimeoutError, WebSocketException, WebSocketDisconnect, ValueError):
        pass
    finally:
        active.discard(patient)
        try:
            await ws.close()
        except (WebSocketDisconnect, RuntimeError):
            pass


def routes():
    return [Route(PREFIX + "/health", health), WebSocketRoute(PREFIX + "/realtime", realtime)]
