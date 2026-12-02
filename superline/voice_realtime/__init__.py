"""The realtime voice call ("like a real phone call": the person can cut in at any time).

The phone opens `wss://<host>/v1/realtime` with its device token and speaks the OpenAI Realtime protocol; this server
relays it to Bailian's Qwen-Omni realtime model with the server's key (secret file `dashscope.key`), owns the session
(persona, date, snapshot, server tools) and runs the server tools itself. The protocol, the phone's own tools, the
transcript sync and the fallback to the ordinary call are in docs/design/realtime-call.md.
"""
from urllib.parse import urlsplit, urlunsplit

from starlette.routing import WebSocketRoute

from ..config import CONFIG
from . import record, relay

# Builds before this one have no realtime client for this server; they keep the ordinary (cascade) call unchanged.
REALTIME_MIN_BUILD = 107
PATH = relay.PATH


def available():
    return CONFIG.realtime_enabled and bool(CONFIG.secret("dashscope.key"))


def bootstrap_block(base, build):
    """`voice.realtime_call` for builds that have the client, when this server can serve calls; otherwise None."""
    if build < REALTIME_MIN_BUILD or not available():
        return None
    origin = urlsplit(base)
    scheme = "wss" if origin.scheme == "https" else "ws"
    return {
        "url": urlunsplit((scheme, origin.netloc, origin.path.rstrip("/") + PATH, "", "")),
        "protocol": "openai-realtime",
        "model": CONFIG.realtime_model,
        "input_sample_rate": 16000,
        "output_sample_rate": 24000,
        "calls_url": base.rstrip("/") + "/app/v1/realtime/calls",
        "max_seconds": CONFIG.realtime_max_s,
    }


def routes():
    return [WebSocketRoute(PATH, relay.endpoint), *record.routes()]
