"""Every difference between the phone's OpenAI Realtime client and Bailian's realtime API, in one place.

The phone speaks the OpenAI Realtime protocol in its GA shape, as the app's realtime client does
(`OpenAiCallProtocol`/`VolcRealtimeClient`): nested `session.audio.{input,output}`, `audio/pcm` at a stated rate,
events named `response.output_audio.*`. Bailian (Qwen-Omni realtime, measured 2026-12-02) speaks the earlier shape:
flat `input_audio_format: pcm16` (16 kHz) and `output_audio_format: pcm24` (24 kHz), events named `response.audio.*`.

Nothing here reads what anybody said; these are field names, rates and byte counts.
"""
from __future__ import annotations

import base64
import binascii
import json

import numpy as np

UPSTREAM_INPUT_RATE = 16000
PHONE_OUTPUT_RATE = 24000
PHONE_INPUT_RATES = (16000, 24000)
# The app's client refuses an audio delta of more than one second (48,000 bytes); half a second keeps a margin.
PHONE_AUDIO_DELTA_BYTES = 24000
MAX_PHONE_AUDIO_FRAME = 2 * 24000  # one second of the phone's 24 kHz audio in one append
TOOL_NAME_CHARS = 64
CLIENT_TOOLS_MAX = 8
CLIENT_TOOL_DESCRIPTION = 1024
CLIENT_TOOL_SCHEMA = 4096

# Bailian's event names -> the names the phone's GA client parses. GA names, if Bailian sends them, pass as they are.
RENAMED = {
    "response.audio.delta": "response.output_audio.delta",
    "response.audio.done": "response.output_audio.done",
    "response.audio_transcript.delta": "response.output_audio_transcript.delta",
    "response.audio_transcript.done": "response.output_audio_transcript.done",
    "response.text.delta": "response.output_text.delta",
    "response.text.done": "response.output_text.done",
}
AUDIO_DELTA = {"response.audio.delta", "response.output_audio.delta"}
AUDIO_DONE = {"response.audio.done", "response.output_audio.done"}
TRANSCRIPT_DELTA = {"response.audio_transcript.delta", "response.output_audio_transcript.delta",
                    "response.text.delta", "response.output_text.delta"}
TRANSCRIPT_DONE = {"response.audio_transcript.done", "response.output_audio_transcript.done",
                   "response.text.done", "response.output_text.done"}
# Upstream events the phone gets with their fields as they are (after renaming). Everything else is the relay's.
PASSED = {"input_audio_buffer.speech_stopped", "input_audio_buffer.committed", "input_audio_buffer.cleared",
          "conversation.item.input_audio_transcription.failed"}


def phone_name(kind):
    return RENAMED.get(kind, kind)


def session_of(event):
    session = event.get("session") if isinstance(event, dict) else None
    return session if isinstance(session, dict) else {}


def _audio(session, side):
    audio = session.get("audio")
    part = audio.get(side) if isinstance(audio, dict) else None
    return part if isinstance(part, dict) else {}


def phone_input_rate(session):
    """The rate of the PCM the phone appends: GA `audio.input.format.rate`, 16 or 24 kHz. Absent means OpenAI's 24 kHz."""
    fmt = _audio(session, "input").get("format")
    rate = fmt.get("rate") if isinstance(fmt, dict) else None
    return rate if type(rate) is int and rate in PHONE_INPUT_RATES else 24000


def phone_instructions(session):
    text = session.get("instructions")
    return text.strip() if isinstance(text, str) else ""


def client_tools(session, reserved):
    """The phone's own tools (things only the phone can do), in Bailian's flat function shape.

    A tool is kept when it is a function with a plain name that is not one of the server's (`reserved`), a description
    and an object schema within size. At most eight; the rest are dropped. Returns (tools by name, dropped count).
    """
    raw = session.get("tools")
    kept, dropped = {}, 0
    for tool in raw if isinstance(raw, list) else ():
        if not isinstance(tool, dict) or tool.get("type", "function") != "function":
            dropped += 1
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name, description, parameters = fn.get("name"), fn.get("description", ""), fn.get("parameters", {"type": "object"})
        try:
            schema_size = len(json.dumps(parameters, ensure_ascii=False))
        except (TypeError, ValueError):
            schema_size = CLIENT_TOOL_SCHEMA + 1
        if (not isinstance(name, str) or not 0 < len(name) <= TOOL_NAME_CHARS
                or not all(c.isascii() and (c.isalnum() or c in "_-") for c in name)
                or name in reserved or name in kept or not isinstance(description, str)
                or len(description) > CLIENT_TOOL_DESCRIPTION or not isinstance(parameters, dict)
                or parameters.get("type") != "object" or schema_size > CLIENT_TOOL_SCHEMA or len(kept) >= CLIENT_TOOLS_MAX):
            dropped += 1
            continue
        kept[name] = {"type": "function", "name": name, "description": description, "parameters": parameters}
    return kept, dropped


def turn_detection(kind, silence_ms):
    if kind == "none":
        return None
    if kind == "server_vad":
        return {"type": "server_vad", "silence_duration_ms": silence_ms}
    return {"type": kind}


def upstream_session(*, instructions, tools, voice, turn, asr_model):
    """The `session` of the one `session.update` the relay sends Bailian (fields as measured on 2026-12-02)."""
    session = {"modalities": ["text", "audio"], "instructions": instructions,
               "input_audio_format": "pcm16", "output_audio_format": "pcm24",
               "input_audio_transcription": {"model": asr_model}, "turn_detection": turn, "tools": tools}
    if voice:
        session["voice"] = voice
    return session


def phone_session(*, model, input_rate, voice, turn, asr_model, tool_names):
    """The session the phone is told about (GA shape). The server's instructions and tools stay on the server."""
    return {"type": "realtime", "object": "realtime.session", "model": model, "output_modalities": ["audio"],
            "audio": {"input": {"format": {"type": "audio/pcm", "rate": input_rate}, "turn_detection": turn,
                                "transcription": {"model": asr_model}},
                      "output": {"format": {"type": "audio/pcm", "rate": PHONE_OUTPUT_RATE}, "voice": voice or "default"}},
            "tools": [{"type": "function", "name": name} for name in tool_names]}


def decode_audio(value, limit):
    """Raw PCM16 bytes of a base64 field, or None when it is not base64, is odd-sized or longer than `limit`."""
    if not isinstance(value, str) or len(value) > (limit + 2) // 3 * 4:
        return None
    try:
        data = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None
    return data if len(data) % 2 == 0 and len(data) <= limit else None


def audio_pieces(data, limit=PHONE_AUDIO_DELTA_BYTES):
    """Raw PCM as phone-sized base64 pieces (each at most `limit` bytes, whole samples)."""
    step = limit - limit % 2
    return [base64.b64encode(data[i:i + step]).decode("ascii") for i in range(0, len(data), step)]


def index(value):
    """An output or content index for the phone: its client refuses a missing or negative one."""
    return value if type(value) is int and value >= 0 else 0


class Downsample24To16:
    """24 kHz to 16 kHz PCM16, stateful across frames: every three input samples become two output samples,
    at input positions 0 and 1.5 (linear interpolation), the same order of filter as the phone's own 16-to-24 kHz step.
    The app is asked to send 16 kHz directly; this serves a stock OpenAI-shaped client that sends 24 kHz."""

    def __init__(self):
        self.carry = np.zeros(0, dtype=np.int32)

    def convert(self, pcm):
        samples = np.concatenate((self.carry, np.frombuffer(pcm, dtype="<i2").astype(np.int32)))
        whole = len(samples) - len(samples) % 3
        self.carry = samples[whole:]
        groups = samples[:whole].reshape(-1, 3)
        out = np.empty((len(groups), 2), dtype=np.int32)
        out[:, 0] = groups[:, 0]
        out[:, 1] = (groups[:, 1] + groups[:, 2]) // 2
        return out.reshape(-1).astype("<i2").tobytes()


def error_event(code, message, *, kind="server_error"):
    """The one error the phone gets. Its client ends the call on any `error`, so only call-ending ones are sent."""
    return {"type": "error", "error": {"type": kind, "code": code, "message": message}}


def ended_event(reason, message):
    return {"type": "superline.call.ended", "reason": reason, "message": message}


def slim_response(response, keep_calls):
    """`response.done`'s response for the phone: status, its own function calls (`keep_calls`) and nothing else.

    The phone's client reads the status and the function calls; transcripts and usage stay here (its frame limit is
    72 KiB). Bailian's `incomplete` (cut short, e.g. by a length limit) reaches the phone as `completed`, and
    `failed` as `cancelled`: either would otherwise end the call on the phone for one bad response."""
    status = response.get("status")
    status = {"incomplete": "completed", "failed": "cancelled"}.get(status, status)
    output = [{"type": "function_call", "call_id": item.get("call_id"), "name": item.get("name"),
               "arguments": item.get("arguments", "")}
              for item in response.get("output") or () if isinstance(item, dict)
              and item.get("type") == "function_call" and item.get("call_id") in keep_calls]
    slim = {"id": response.get("id"), "object": "realtime.response", "status": status, "output": output}
    if isinstance(response.get("metadata"), dict):
        slim["metadata"] = response["metadata"]
    return slim
