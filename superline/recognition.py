"""Relay enrolled devices to the operator's private speech service."""
import asyncio
import os
from urllib.parse import urlsplit

import httpx
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocketDisconnect
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from . import auth

PREFIX = "/inputbase/voice-input"
LOCAL = "http://127.0.0.1:18454"
active = set()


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

            async def from_device():
                total = 0
                idle_timeout = max(40, finish_timeout_s() + 5)
                while True:
                    event = await asyncio.wait_for(ws.receive(), idle_timeout)
                    if event["type"] == "websocket.disconnect":
                        return
                    data = event.get("bytes") if event.get("bytes") is not None else event["text"]
                    total += len(data)
                    if len(data) > 65536 or total > 6 * 1024 * 1024:
                        return
                    await peer.send(data)

            async def from_engine():
                async for frame in peer:
                    if isinstance(frame, str):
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
