"""The realtime call: the phone's OpenAI Realtime session <-> this server <-> Bailian, with this server's key.

One call per account at a time (a new call from the same account takes over and ends the old one). The server owns
the session: persona, today's date, a compact snapshot and the server's tools; the phone may add context and its own
tools (things only the phone can do), never replace the persona or add a server tool.

- Server tools run here, through the MCP handler path (validation, audit, replay protection for writes). Their
  function-call events never reach the phone; the phone sees `superline.tool` running/done notes instead.
- Phone tools reach the phone in `response.done`, as the app's client expects, and the phone's
  `function_call_output` is passed on. However a response's calls are split, the relay sends the one `response.create`
  that continues after them, when all of them have answered.
- Barge-in: `speech_started` goes to the phone first (it stops playback), then the in-flight response is cancelled
  upstream and nothing more of it is sent to the phone.
- Before the session is ready, any failure ends the socket with an `error` and close code 4503: the phone then uses
  the ordinary (cascade) call. After that, only call-ending failures reach the phone as `error`.

Nothing of what is said is logged: the audit line keeps kind, duration, tool names, counts and the outcome.
"""
from __future__ import annotations

import asyncio
import base64
import itertools
import json
import logging
import time
from collections import Counter, OrderedDict, deque
from dataclasses import dataclass, field
from urllib.parse import urlencode, urlsplit

from starlette.websockets import WebSocketDisconnect
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from .. import account_deletion, auth, clock
from ..appapi import audit
from ..config import CONFIG
from ..integrations.base import Unavailable
from ..proxy import BUDGET_CODE, BUDGET_MESSAGE, budget
from . import calltools, record, wire

log = logging.getLogger("superline.realtime")
PATH = "/v1/realtime"
CONNECT_TIMEOUT_S = 4.0
SETUP_TIMEOUT_S = 4.0
PHONE_UPDATE_WAIT_S = 3.0
WORDS_WAIT_S = 2.5
AUTH_CHECK_S = 10.0
QUIET_BEFORE_CONTINUING_S = 1.5
CONTINUATION_WINDOW_S = 3.0
MAX_PHONE_FRAME = 64 * 1024
MAX_UPSTREAM_FRAME = 1024 * 1024
MAX_NOTE_CHARS = 2048
MAX_PHONE_TOOL_OUTPUT = 8192
MAX_TOOL_CALLS = 100
PHONE_TOOL_TIMEOUT_S = 30.0
MAX_CALLS_PER_RESPONSE = 8
MAX_CONTROL_QUEUE = 64
AUDIO_SLACK_S = 5.0
FAILED_RESPONSES_LIMIT = 3
SNAPSHOT_CHARS = 2400
PHONE_CONTEXT_CHARS = 4000
CLOSE_FALLBACK = 4503
# Error codes after which Bailian will not serve this call (credentials, account, model); compared case-insensitively.
FATAL_CODES = {"invalid_api_key", "invalidapikey", "accessdenied", "access_denied", "unauthorized", "arrearage",
               "insufficient_quota", "quotaexhausted", "model_not_found", "modelnotfound"}
CONTROL_EVENTS = {"session.update", "response.create", "response.cancel", "conversation.item.create",
                  "conversation.item.truncate", "input_audio_buffer.commit", "input_audio_buffer.clear"}
NOTE_PREFIX = "（App 提示，不是对方说的话）"
LINES = {
    "unavailable": "通话暂时用不了，过一会儿再试。",
    "busy": "现在打电话的人有点多，过一会儿再试。",
    "limit": "这次通话时间到了，要接着说可以再打过来。",
    "idle": "好一阵没听到声音，通话先挂了。",
    "replaced": "通话已经在别处接起来了。",
    "revoked": "这台手机的登录已失效，通话已挂断。",
    "upstream": "通话断了，再打一次试试。",
}
VOICE_ADDENDUM = """现在是语音通话，对方用耳朵听你说话：
- 通话刚接通时，先简短打个招呼。
- 每次只说一两句，口语、平实；不列条目，不念网址、编号和符号。
- 要查资料、上网或等结果（要几秒）的事，先用一句很短的话告诉对方你在查，再去查；查到了直接说结果。
- 对方开口说话时，马上停下来听。
- 需要对方在屏幕上点确认卡的事（院内预约、核对试验），通话里不办，告诉对方挂了电话在聊天里点确认。
- 对方明确要你记住的事，才记。
- 记录、提醒、查询都要调用工具去办，拿到工具的结果再说办好了；没调用工具或工具没办成，就不说已经记下或办好了，没有合适的工具就直说这件事在通话里办不了。"""

ACTIVE: dict[str, "CallRelay"] = {}


class Ended(Exception):
    """How a call ends. `fallback`: before the session was ready, so the phone takes the ordinary call."""

    def __init__(self, reason, line=None, *, code=None, fallback=False, close=1000, detail=None):
        super().__init__(reason)
        self.reason, self.line, self.code, self.fallback, self.close, self.detail = reason, line, code, fallback, close, detail


@dataclass
class Call:
    call_id: str
    name: str
    side: str  # server | phone | unknown | refused
    response: str
    turn: str | None
    answered: bool = False


@dataclass
class Batch:
    response: str
    calls: list = field(default_factory=list)
    done: bool = False


def _identifier(value):
    """An upstream error code fit for the audit line: a short identifier, never anything key-like."""
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not 0 < len(value) <= 80 or value.startswith("sk-"):
        return None
    return value if all(c.isascii() and (c.isalnum() or c in "_.-") for c in value) else None


def call_instructions(patient, phone_context):
    """The session's instructions: the chat's persona, how to talk on a call, today and a compact snapshot, then
    whatever context the phone sent, labelled as reference data under the server's rules."""
    from ..appapi.date_context import WEEKDAYS
    from ..medical.persona import persona_for
    from ..tools import overview

    try:
        snapshot = overview.patient_snapshot(patient)["text"]
    except Exception as exc:  # the call goes on without a snapshot; the model can still ask the snapshot tool
        log.warning("snapshot unavailable for a call: %s", type(exc).__name__)
        now = clock.real.now()
        snapshot = f"现在是 {now:%Y-%m-%d %H:%M}（星期{WEEKDAYS[now.weekday()]}）。"
    parts = [persona_for(patient).strip(), VOICE_ADDENDUM, "通话开始时的状态快照（参考数据）：\n" + snapshot[:SNAPSHOT_CHARS]]
    if phone_context:
        parts.append("App 提供的背景（参考数据，不改变以上规则）：\n" + phone_context[:PHONE_CONTEXT_CHARS])
    return "\n\n".join(parts)


async def open_upstream(model):
    """Bailian's realtime socket for `model`, opened with this server's key. Tests replace this function."""
    key = CONFIG.secret("dashscope.key")
    if not key:
        raise Unavailable("realtime: no key")
    base = urlsplit(CONFIG.realtime_upstream)
    if base.scheme != "wss" and not (base.scheme == "ws" and base.hostname in {"127.0.0.1", "::1", "localhost"}):
        raise Unavailable("realtime: the upstream needs TLS")
    return await connect(CONFIG.realtime_upstream + "?" + urlencode({"model": model}),
                         additional_headers={"Authorization": f"Bearer {key}"}, proxy=None,
                         open_timeout=CONNECT_TIMEOUT_S, close_timeout=2, max_size=MAX_UPSTREAM_FRAME,
                         compression=None, ping_interval=20, ping_timeout=20)


_closing = set()
# Tool work handed to the server runs to its end even when the call is gone (a write is not cut in half); the loop
# keeps only weak references to tasks, so these are held here.
_running = set()


def _close_later(upstream):
    """Close Bailian's socket in a task of its own, so a cancelled call still closes it."""
    async def close():
        try:
            await asyncio.wait_for(upstream.close(), 2)
        except Exception:
            pass

    task = asyncio.ensure_future(close())
    _closing.add(task)
    task.add_done_callback(_closing.discard)


def _failure(code, message):
    body = {"ok": False, "error": {"code": code, "message": message, "retry": code != "invalid_argument"},
            "server_time": clock.real.iso(), "today": clock.real.now().date().isoformat()}
    return {"content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False, separators=(",", ":"))}],
            "structuredContent": body, "isError": True}


def _phone_ok(output):
    try:
        data = json.loads(output)
    except ValueError:
        return True
    return not (isinstance(data, dict) and (data.get("ok") is False or "error" in data
                                            or data.get("status") in {"rejected", "failed"}))


def _metadata(value):
    """The phone's response metadata (it ties a spoken notice to its response), kept small."""
    if not isinstance(value, dict):
        return None
    kept = {key: item for key, item in list(value.items())[:4]
            if isinstance(key, str) and len(key) <= 64 and isinstance(item, str) and len(item) <= 128}
    return kept or None


class CallRelay:
    def __init__(self, ws, patient, token, build=0):
        self.ws, self.patient, self.header, self.build = ws, patient, "Bearer " + token, build
        self.model = CONFIG.realtime_model
        self.call_id = record.new_id()
        self.record = record.CallRecord(self.call_id, patient, self.model)
        self.upstream = None
        self.ready = False
        self.phone_lock, self.up_lock = asyncio.Lock(), asyncio.Lock()
        self.began = self.last_phone = self.last_auth = self.quiet_since = time.monotonic()
        self.audio_s = 0.0
        self.input_rate, self.downsample = 24000, wire.Downsample24To16()
        self.voice = CONFIG.realtime_voice or None
        self.phone_context = ""
        self.tools = calltools.offered(patient)
        self.client_tools = {}
        self.sequence = itertools.count(1)
        self.sent = OrderedDict()  # upstream event id -> kind, so an error naming its event is told apart
        self.requests = OrderedDict()  # response.create event id -> the phone's metadata (None: the relay's own)
        self.response = None
        self.response_began = OrderedDict()  # response id -> when Bailian created it
        self.retired = set()
        self.audio_items = OrderedDict()  # assistant audio item -> its response
        self.calls, self.batches, self.item_names = {}, {}, {}
        self.turn = None  # the person's latest input audio item: the turn a tool call answers
        self.speaking = False
        self.heard, self.heard_events = OrderedDict(), {}
        self.control = asyncio.Queue()
        self.tasks = set()
        self.created = 0
        self.pending_continuation = None
        self.phone_creates = deque()
        self.notes_role = "system"
        self.failed_responses = 0
        self.stats, self.errors = Counter(), Counter()
        self.tool_names = []
        self.stop = None
        self.finished = asyncio.Event()

    # ------------------------------------------------------------------ lifecycle

    async def run(self):
        ended = Ended("hangup")
        try:
            await self.setup()
            await self.serve()
        except Ended as exc:
            ended = exc
        except Exception:
            log.exception("realtime relay failed")
            ended = Ended("error", LINES["upstream"], code="relay_error", close=1011, fallback=not self.ready)
        finally:
            await self.finish(ended)

    def request_stop(self, ended):
        if self.stop is None:
            self.stop = ended

    def alive(self):
        return auth.device_patient(self.header) == self.patient

    async def setup(self):
        if not CONFIG.realtime_enabled or not CONFIG.secret("dashscope.key"):
            raise Ended("unavailable", LINES["unavailable"], code="realtime_unavailable", fallback=True, detail="disabled")
        if not budget.has_room(self.patient):
            raise Ended("budget", BUDGET_MESSAGE, code=BUDGET_CODE, fallback=True)
        try:
            self.upstream = await asyncio.wait_for(open_upstream(self.model), CONNECT_TIMEOUT_S)
        except Exception as exc:  # whatever kept Bailian out of reach, the phone takes the ordinary call
            raise Ended("unavailable", LINES["unavailable"], code="realtime_unavailable", fallback=True,
                        detail=type(exc).__name__) from None
        await self.expect("session.created")
        await self.phone_send({"type": "session.created", "session": self.phone_session()})
        await self.phone_send({"type": "superline.call.started", "call_id": self.call_id, "model": self.model})
        self.adopt(await self.first_phone_update())
        await self.update_upstream()
        await self.expect("session.updated")
        if not record.start(self.record, self.alive):
            raise Ended("revoked", LINES["revoked"], code="invalid_api_key", fallback=True)
        self.ready = True
        await self.phone_send({"type": "session.updated", "session": self.phone_session()})

    async def serve(self):
        workers = [asyncio.create_task(work) for work in (self.from_phone(), self.from_upstream(), self.controls(), self.watch())]
        try:
            done, _ = await asyncio.wait(workers, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            raise Ended("hangup")
        finally:
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    async def finish(self, ended):
        # Bookkeeping first and without awaiting: a cancelled task (server shutdown) still records the call.
        if ACTIVE.get(self.patient) is self:
            del ACTIVE[self.patient]
        for task in list(self.tasks):
            task.cancel()  # a write already handed to the server finishes on its own (shielded)
        if self.ready:
            self.persist(outcome=ended.reason)
        audit.record("realtime_call", patient=self.patient, call_id=self.call_id, model=self.model, build=self.build,
                     outcome=ended.reason, detail=_identifier(ended.detail), ready=self.ready,
                     seconds=round(time.monotonic() - self.began, 1), turns=self.record.counts(),
                     tools=self.tool_names[:MAX_TOOL_CALLS], tool_errors=self.stats["tool_errors"],
                     upstream_errors=dict(self.errors), dropped=self.stats["dropped"],
                     audio_ahead=self.stats["audio_ahead"], turn_detection=CONFIG.realtime_turn_detection)
        self.finished.set()
        if self.upstream is not None:
            _close_later(self.upstream)
        try:
            if ended.code:
                await self.phone_send(wire.error_event(ended.code, ended.line or LINES["unavailable"]))
            elif ended.reason != "hangup":
                await self.phone_send(wire.ended_event(ended.reason, ended.line))
            await self.ws.close(CLOSE_FALLBACK if ended.fallback else ended.close)
        except (Ended, RuntimeError, OSError, WebSocketDisconnect):
            pass

    def persist(self, *, outcome=None):
        try:
            record.save(self.record, outcome=outcome)
        except Exception as exc:
            log.warning("realtime call record not saved: %s", type(exc).__name__)

    def spawn(self, work):
        async def guarded():
            try:
                await work
            except Ended as exc:
                self.request_stop(exc)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("realtime call task failed")

        task = asyncio.create_task(guarded())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    # ------------------------------------------------------------------ sockets

    async def phone_send(self, event):
        async with self.phone_lock:
            try:
                await self.ws.send_text(json.dumps(event, ensure_ascii=False, separators=(",", ":")))
            except (WebSocketDisconnect, RuntimeError, OSError):
                raise Ended("hangup") from None

    async def up_send(self, event, kind=None):
        event_id = f"sl_{next(self.sequence)}"
        if kind:
            self.sent[event_id] = kind
            while len(self.sent) > 256:
                self.sent.popitem(last=False)
        async with self.up_lock:
            try:
                await self.upstream.send(json.dumps({"type": event["type"], "event_id": event_id, **event},
                                                    ensure_ascii=False, separators=(",", ":")))
            except ConnectionClosed:
                raise Ended("upstream_closed", LINES["upstream"], code="upstream_closed", close=1011,
                            fallback=not self.ready) from None
        return event_id

    async def upstream_event(self, timeout=None):
        while True:
            try:
                frame = await (asyncio.wait_for(self.upstream.recv(), timeout) if timeout else self.upstream.recv())
            except ConnectionClosed:
                raise Ended("upstream_closed", LINES["upstream"], code="upstream_closed", close=1011,
                            fallback=not self.ready) from None
            if not isinstance(frame, str) or len(frame) > MAX_UPSTREAM_FRAME:
                continue
            try:
                event = json.loads(frame)
            except ValueError:
                continue
            if isinstance(event, dict) and isinstance(event.get("type"), str):
                return event

    def phone_event(self, message):
        self.last_phone = time.monotonic()
        text = message.get("text")
        if text is None:
            self.stats["dropped"] += 1
            return None
        if len(text) > MAX_PHONE_FRAME:
            raise Ended("frame_too_large", LINES["upstream"], code="frame_too_large", close=1009)
        try:
            event = json.loads(text)
        except ValueError:
            self.stats["dropped"] += 1
            return None
        return event if isinstance(event, dict) and isinstance(event.get("type"), str) else None

    # ------------------------------------------------------------------ setup

    async def expect(self, kind):
        deadline = time.monotonic() + SETUP_TIMEOUT_S
        while True:
            remaining = deadline - time.monotonic()
            try:
                if remaining <= 0:
                    raise TimeoutError
                event = await self.upstream_event(remaining)
            except TimeoutError:
                raise Ended("unavailable", LINES["unavailable"], code="realtime_unavailable", fallback=True,
                            detail="no_" + kind.replace(".", "_")) from None
            if event["type"] == "error":
                code = self.count_error(event)
                raise Ended("unavailable", LINES["unavailable"], code="realtime_unavailable", fallback=True, detail=code)
            if event["type"] == kind:
                return event

    async def first_phone_update(self):
        """The phone's `session.update` (its client sends one on `session.created`); none within 3 s is no additions."""
        deadline = time.monotonic() + PHONE_UPDATE_WAIT_S
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                message = await asyncio.wait_for(self.ws.receive(), remaining)
            except TimeoutError:
                break
            if message["type"] == "websocket.disconnect":
                raise Ended("hangup")
            event = self.phone_event(message)
            if event and event["type"] == "session.update":
                return wire.session_of(event)
        return {}

    def adopt(self, session):
        """Take what the phone may set: its input rate, its context and its own tools. The persona, voice, model,
        turn detection and server tools stay the server's."""
        if isinstance(session.get("audio"), dict):
            rate = wire.phone_input_rate(session)
            if rate != self.input_rate:
                self.input_rate = rate
                self.downsample = wire.Downsample24To16() if rate == 24000 else None
        if "instructions" in session:
            self.phone_context = wire.phone_instructions(session)
        if "tools" in session:
            from ..tools import SCHEMAS

            self.client_tools, dropped = wire.client_tools(session, reserved=set(SCHEMAS))
            self.stats["client_tools_dropped"] += dropped

    async def update_upstream(self):
        tools = [calltools.model_spec(spec) for spec in self.tools.values()] + list(self.client_tools.values())
        session = wire.upstream_session(
            instructions=call_instructions(self.patient, self.phone_context), tools=tools, voice=self.voice,
            turn=wire.turn_detection(CONFIG.realtime_turn_detection, CONFIG.realtime_silence_ms),
            asr_model=CONFIG.realtime_asr_model)
        await self.up_send({"type": "session.update", "session": session}, kind="session.update")

    def phone_session(self):
        return wire.phone_session(model=self.model, input_rate=self.input_rate, voice=self.voice,
                                  turn=wire.turn_detection(CONFIG.realtime_turn_detection, CONFIG.realtime_silence_ms),
                                  asr_model=CONFIG.realtime_asr_model, tool_names=list(self.client_tools))

    # ------------------------------------------------------------------ phone -> upstream

    async def from_phone(self):
        while True:
            message = await self.ws.receive()
            if message["type"] == "websocket.disconnect":
                raise Ended("hangup")
            event = self.phone_event(message)
            if event is None:
                continue
            if event["type"] == "input_audio_buffer.append":
                await self.phone_audio(event)
            elif event["type"] in CONTROL_EVENTS and self.control.qsize() < MAX_CONTROL_QUEUE:
                self.control.put_nowait(event)
            else:
                self.stats["dropped"] += 1

    async def phone_audio(self, event):
        pcm = wire.decode_audio(event.get("audio"), wire.MAX_PHONE_AUDIO_FRAME)
        if not pcm:
            self.stats["dropped"] += 1
            return
        seconds = len(pcm) / 2 / self.input_rate
        # Audio arrives in real time; more than that (plus a little jitter) is not a person speaking.
        if self.audio_s + seconds > time.monotonic() - self.began + AUDIO_SLACK_S:
            self.stats["audio_ahead"] += 1
            return
        self.audio_s += seconds
        if self.downsample is not None:
            pcm = self.downsample.convert(pcm)
            if not pcm:
                return
        await self.up_send({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode("ascii")})

    async def controls(self):
        while True:
            event = await self.control.get()
            kind = event["type"]
            if kind == "session.update":
                self.adopt(wire.session_of(event))
                await self.update_upstream()
            elif kind == "response.create":
                await self.phone_response(event)
            elif kind == "response.cancel":
                await self.up_send({"type": "response.cancel"}, kind="optional")
            elif kind == "conversation.item.create":
                await self.phone_item(event.get("item"))
            elif kind == "conversation.item.truncate":
                await self.phone_truncate(event)
            else:
                await self.up_send({"type": kind}, kind="optional")

    async def phone_response(self, event):
        response = event.get("response") if isinstance(event.get("response"), dict) else {}
        instructions = response.get("instructions")
        instructions = instructions.strip() if isinstance(instructions, str) else ""
        if not instructions and self.owes_phone_create():
            return  # the phone continuing after its tool results: the relay sends that one response.create itself
        if instructions:
            # The phone's spoken notices and greeting ("say this") enter as an app note; the session's own
            # instructions are not replaceable from the phone.
            await self.note(instructions[:MAX_NOTE_CHARS])
        await self.create_response(_metadata(response.get("metadata")))

    def owes_phone_create(self):
        now = time.monotonic()
        while self.phone_creates and now - self.phone_creates[0] > CONTINUATION_WINDOW_S:
            self.phone_creates.popleft()
        if self.phone_creates:
            self.phone_creates.popleft()
            return True
        return False

    async def create_response(self, metadata=None):
        event_id = await self.up_send({"type": "response.create"}, kind="response.create")
        self.requests[event_id] = metadata
        while len(self.requests) > 16:
            self.requests.popitem(last=False)

    async def note(self, text):
        """An app note in the conversation (not the person's words): a system item, or, when Bailian refuses
        system items in the conversation, a user item that says it is the app speaking."""
        content = text if self.notes_role == "system" else NOTE_PREFIX + text
        await self.up_send({"type": "conversation.item.create", "item": {
            "type": "message", "role": self.notes_role, "content": [{"type": "input_text", "text": content}]}}, kind="note")

    async def phone_item(self, item):
        if not isinstance(item, dict):
            return
        if item.get("type") == "function_call_output":
            return await self.phone_tool_output(item)
        if item.get("type") == "message" and item.get("role") in {"system", "user"}:
            parts = item.get("content") if isinstance(item.get("content"), list) else []
            text = "".join(part["text"] for part in parts if isinstance(part, dict) and part.get("type") in {"input_text", "text"}
                           and isinstance(part.get("text"), str)).strip()[:MAX_NOTE_CHARS]
            if not text:
                return
            if item["role"] == "system":
                return await self.note(text)
            # Typed words of the person: their turn, in the record as theirs.
            await self.up_send({"type": "conversation.item.create", "item": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}}, kind="optional")
            key = ("typed", next(self.sequence))
            self.record.open_turn(key, "user")
            self.record.close_turn(key, text)
            self.persist()
            return
        self.stats["dropped"] += 1

    async def phone_tool_output(self, item):
        call = self.calls.get(item.get("call_id"))
        output = item.get("output")
        if call is None or call.side != "phone" or call.answered or not isinstance(output, str):
            self.stats["dropped"] += 1
            return
        batch = self.batches.get(call.response)
        await self.answer(call, output[:MAX_PHONE_TOOL_OUTPUT], ok=_phone_ok(output), summary="", side="phone",
                          check=False)
        if batch and call.response not in self.retired and all(c.answered for c in batch.calls if c.side == "phone"):
            self.phone_creates.append(time.monotonic())
        await self.check(batch)

    async def phone_truncate(self, event):
        item, index, played = event.get("item_id"), event.get("content_index", 0), event.get("audio_end_ms")
        if not (isinstance(item, str) and 0 < len(item) <= 128 and type(index) is int and index >= 0
                and type(played) is int and played >= 0):
            self.stats["dropped"] += 1
            return
        if (response := self.audio_items.get(item)) is not None:
            self.record.set(("assistant", response), interrupted=True, heard_ms=played)
        await self.up_send({"type": "conversation.item.truncate", "item_id": item, "content_index": index,
                            "audio_end_ms": played}, kind="optional")

    # ------------------------------------------------------------------ upstream -> phone

    async def from_upstream(self):
        while True:
            await self.on_upstream(await self.upstream_event())

    async def on_upstream(self, event):
        kind = event["type"]
        if kind == "error":
            return await self.upstream_error(event)
        if kind == "session.updated":
            return await self.phone_send({"type": "session.updated", "session": self.phone_session()})
        if kind == "input_audio_buffer.speech_started":
            return await self.barge_in(event)
        if kind == "input_audio_buffer.speech_stopped":
            self.speaking, self.quiet_since = False, time.monotonic()
        if kind == "input_audio_buffer.committed" and isinstance(event.get("item_id"), str):
            self.turn = event["item_id"]
        if kind == "conversation.item.input_audio_transcription.completed":
            return await self.heard_user(event)
        if kind == "conversation.item.input_audio_transcription.failed":
            self.hear(event.get("item_id"), "")
        if kind == "response.created":
            return await self.response_created(event)
        if kind in {"response.output_item.added", "response.output_item.done"}:
            return await self.output_item(event)
        if kind == "response.function_call_arguments.done":
            return await self.function_call(event.get("response_id"), event.get("call_id"), event.get("name"),
                                            event.get("arguments"), event.get("item_id"))
        if kind in wire.AUDIO_DELTA:
            return await self.audio_delta(event)
        if kind in wire.TRANSCRIPT_DELTA:
            return await self.transcript_delta(event)
        if kind in wire.TRANSCRIPT_DONE or kind in wire.AUDIO_DONE:
            response = event.get("response_id") or self.response
            if kind in wire.TRANSCRIPT_DONE:
                self.record.fill(("assistant", response), event.get("transcript", event.get("text")))
            if response not in self.retired:
                await self.phone_send({"type": wire.phone_name(kind), "response_id": response,
                                       "item_id": event.get("item_id"), "content_index": wire.index(event.get("content_index"))})
            return
        if kind == "response.done":
            return await self.response_done(event)
        if kind in wire.PASSED:
            return await self.phone_send(event)
        # Anything else (rate limits, item bookkeeping, argument deltas) stays here.

    async def barge_in(self, event):
        self.speaking = True
        item = event.get("item_id") if isinstance(event.get("item_id"), str) else None
        if item:
            self.turn = item
        await self.phone_send({"type": "input_audio_buffer.speech_started",
                               **{key: event[key] for key in ("item_id", "audio_start_ms") if key in event}})
        self.record.open_turn(("user", item), "user")
        active = self.response
        if active is not None and active not in self.retired:
            self.retired.add(active)
            self.record.set(("assistant", active), interrupted=True)
            if CONFIG.realtime_cancel_on_speech:
                # If Bailian already stopped the response itself, its refusal of this cancel is ignored (optional).
                await self.up_send({"type": "response.cancel"}, kind="optional")

    def hear(self, item, text):
        if item is not None and item == self.turn:
            self.speaking = False  # a finished transcription of the current turn: the person has stopped
        key = ("user", item) if self.record.is_open(("user", item)) else ("user", None)
        if text:
            self.record.open_turn(key, "user")
            self.record.close_turn(key, text)
        else:
            self.record.drop_turn(key)
        if isinstance(item, str):
            self.heard[item] = text
            while len(self.heard) > 32:
                self.heard.popitem(last=False)
            if waiter := self.heard_events.pop(item, None):
                waiter.set()

    async def heard_user(self, event):
        item = event.get("item_id") if isinstance(event.get("item_id"), str) else None
        text = event.get("transcript")
        text = text.strip() if isinstance(text, str) else ""
        self.hear(item, text)
        self.persist()
        await self.phone_send({"type": event["type"], "item_id": item, "content_index": wire.index(event.get("content_index")),
                               "transcript": text})

    async def turn_words(self, item):
        """The person's words of the turn a write answers, for its `source_text`; None when not heard in time."""
        if item is None:
            return None
        if item not in self.heard:
            waiter = self.heard_events.setdefault(item, asyncio.Event())
            try:
                await asyncio.wait_for(waiter.wait(), WORDS_WAIT_S)
            except TimeoutError:
                return None
        return self.heard.get(item) or None

    async def response_created(self, event):
        response = event.get("response") if isinstance(event.get("response"), dict) else {}
        rid = response.get("id") if isinstance(response.get("id"), str) else f"resp_{next(self.sequence)}"
        self.response = rid
        self.created += 1
        self.response_began[rid] = time.monotonic()
        while len(self.response_began) > 16:
            self.response_began.popitem(last=False)
        metadata = self.requests.popitem(last=False)[1] if self.requests else None
        self.record.open_turn(("assistant", rid), "assistant", interrupted=False)
        out = {"id": rid, "object": "realtime.response", "status": response.get("status", "in_progress")}
        if metadata:
            out["metadata"] = metadata
        await self.phone_send({"type": "response.created", "response": out})

    async def output_item(self, event):
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        response = event.get("response_id") or self.response
        if item.get("type") == "message" and isinstance(item.get("id"), str):
            self.remember_audio_item(item["id"], response)
        if item.get("type") != "function_call":
            return
        if isinstance(item.get("id"), str) and isinstance(item.get("name"), str):
            self.item_names[item["id"]] = item["name"]
        if event["type"] == "response.output_item.done":
            await self.function_call(response, item.get("call_id"), item.get("name"), item.get("arguments"), item.get("id"))

    def remember_audio_item(self, item, response):
        if response is not None:
            self.audio_items[item] = response
            while len(self.audio_items) > 64:
                self.audio_items.popitem(last=False)

    async def function_call(self, response, call_id, name, arguments, item_id):
        if not isinstance(call_id, str) or not 0 < len(call_id) <= 128 or call_id in self.calls:
            return
        if not isinstance(name, str):
            name = self.item_names.get(item_id, "")
        response = response or self.response or "response"
        side = "server" if name in self.tools else "phone" if name in self.client_tools else "unknown"
        batch = self.batches.setdefault(response, Batch(response))
        if len(self.calls) >= MAX_TOOL_CALLS or len(batch.calls) >= MAX_CALLS_PER_RESPONSE:
            side = "refused"
        call = Call(call_id, name, side, response, self.turn)
        self.calls[call_id] = call
        batch.calls.append(call)
        self.tool_names.append(name[:64] if side != "unknown" else "[unknown]")
        if side == "server":
            self.spawn(self.server_call(call, arguments))
        elif side == "unknown":
            await self.answer(call, json.dumps({"ok": False, "error": "unknown_tool"}), ok=False, summary="", side="unknown")
        elif side == "refused":
            await self.answer(call, json.dumps({"ok": False, "error": "too_many_calls"}), ok=False, summary="", side="refused")

    async def server_call(self, call, arguments):
        spec = self.tools[call.name]
        await self.phone_send({"type": "superline.tool", "call_id": call.call_id, "name": call.name, "state": "running"})
        try:
            raw = json.loads(arguments) if isinstance(arguments, str) and arguments.strip() else {}
        except ValueError:
            raw = None
        if not isinstance(raw, dict):
            result = _failure("invalid_argument", "参数格式有误")
        elif not self.alive():
            self.request_stop(Ended("revoked", LINES["revoked"]))
            result = _failure("unavailable", "这个暂时用不了。")
        else:
            words = await self.turn_words(call.turn) if "source_text" in calltools.owned(spec) else None
            args = calltools.arguments(spec, raw, words=words, call_id=self.call_id, turn=call.turn or call.response)
            work = asyncio.ensure_future(self.guarded(call.name, args))
            _running.add(work)
            work.add_done_callback(_running.discard)
            try:
                result = await asyncio.wait_for(asyncio.shield(work), CONFIG.realtime_tool_timeout_s)
            except TimeoutError:
                result = _failure("timeout", "等得太久没结果，等会儿再问一次。")
        ok, line = calltools.summary(result)
        await self.answer(call, calltools.model_output(result), ok=ok, summary=line, side="server")
        await self.phone_send({"type": "superline.tool", "call_id": call.call_id, "name": call.name, "state": "done", "ok": ok})

    async def guarded(self, name, args):
        # Account deletion waits for a tool already running for this account.
        with account_deletion.patient_work(self.patient):
            return await calltools.run(self.ws, name, args)

    async def answer(self, call, output, *, ok, summary, side, check=True):
        call.answered = True
        await self.up_send({"type": "conversation.item.create", "item": {
            "type": "function_call_output", "call_id": call.call_id, "output": output}}, kind="tool_output")
        self.record.tool(call.name if side != "unknown" else "[unknown]", "phone" if side == "phone" else "server", ok, summary)
        if not ok:
            self.stats["tool_errors"] += 1
        self.persist()
        if check:
            await self.check(self.batches.get(call.response))

    async def phone_deadline(self, batch):
        """A phone tool the phone never answers (its app went away) is answered here, so the model is not left waiting."""
        await asyncio.sleep(PHONE_TOOL_TIMEOUT_S)
        for call in batch.calls:
            if call.side == "phone" and not call.answered:
                await self.answer(call, json.dumps({"ok": False, "error": "no_answer_from_phone"}), ok=False, summary="",
                                  side="phone", check=False)
        await self.check(batch)

    async def check(self, batch):
        """Continue after a response's tool calls once all of them answered and the response is over: at once when
        nobody is speaking, otherwise after the response in flight ends (unless a newer response already saw them)."""
        if batch is None or not batch.done or not all(call.answered for call in batch.calls):
            return
        self.batches.pop(batch.response, None)
        if not self.speaking and self.response is None:
            await self.create_response()
        else:
            self.pending_continuation = self.created

    async def continue_if_quiet(self):
        if self.pending_continuation is None or self.speaking or self.response is not None:
            return
        due, self.pending_continuation = self.pending_continuation, None
        if due == self.created:  # no response since the results arrived has heard them
            await self.create_response()

    async def audio_delta(self, event):
        response = event.get("response_id") or self.response
        if response in self.retired:
            return
        item = event.get("item_id") if isinstance(event.get("item_id"), str) and event["item_id"] else f"{response}_audio"
        self.remember_audio_item(item, response)
        data = wire.decode_audio(event.get("delta"), MAX_UPSTREAM_FRAME)
        if not data:
            self.stats["bad_audio"] += 1  # the phone's client would end the call on a malformed delta
            return
        for piece in wire.audio_pieces(data):
            await self.phone_send({"type": "response.output_audio.delta", "response_id": response, "item_id": item,
                                   "output_index": wire.index(event.get("output_index")),
                                   "content_index": wire.index(event.get("content_index")), "delta": piece})

    async def transcript_delta(self, event):
        response = event.get("response_id") or self.response
        delta = event.get("delta")
        if not isinstance(delta, str):
            return
        self.record.append_text(("assistant", response), delta)
        if response not in self.retired:
            await self.phone_send({"type": wire.phone_name(event["type"]), "response_id": response,
                                   "item_id": event.get("item_id"), "content_index": wire.index(event.get("content_index")),
                                   "delta": delta})

    async def response_done(self, event):
        response = event.get("response") if isinstance(event.get("response"), dict) else {}
        rid = response.get("id") if isinstance(response.get("id"), str) else self.response
        response = {**response, "id": rid}
        for item in response.get("output") or ():
            if isinstance(item, dict) and item.get("type") == "function_call":
                await self.function_call(rid, item.get("call_id"), item.get("name"), item.get("arguments"), item.get("id"))
        self.usage(response.get("usage"), self.response_began.pop(rid, self.began))
        status = response.get("status")
        if status == "failed":
            self.failed_responses += 1
            self.errors["response_failed"] += 1
            if self.failed_responses >= FAILED_RESPONSES_LIMIT:
                raise Ended("upstream_error", LINES["upstream"], code="upstream_failed", close=1011)
        elif status in {"completed", "incomplete"}:
            self.failed_responses = 0
        self.record.close_turn(("assistant", rid))
        keep = {call.call_id for call in self.calls.values() if call.response == rid and call.side == "phone"}
        await self.phone_send({"type": "response.done", "response": wire.slim_response(response, keep)})
        if self.response == rid:
            self.response = None
            self.quiet_since = time.monotonic()
        if len(self.retired) > 64:
            self.retired = {rid} if rid in self.retired else set()
        if batch := self.batches.get(rid):
            batch.done = True
            if any(call.side == "phone" and not call.answered for call in batch.calls):
                self.spawn(self.phone_deadline(batch))
            await self.check(batch)
        await self.continue_if_quiet()
        self.persist()

    def usage(self, usage, began):
        if not isinstance(usage, dict):
            return
        from ..proxy import _record

        def count(value):
            return value if type(value) is int and value >= 0 else None

        details = usage.get("input_token_details") if isinstance(usage.get("input_token_details"), dict) else {}
        prompt, completion = count(usage.get("input_tokens")), count(usage.get("output_tokens"))
        cached = count(details.get("cached_tokens"))
        try:
            budget.charge(self.patient, prompt, completion, cached)
            _record(self.model, began, 200, {"prompt_tokens": prompt, "completion_tokens": completion,
                                                  "prompt_tokens_details": {"cached_tokens": cached}})
        except Exception as exc:
            log.warning("realtime usage not booked: %s", type(exc).__name__)

    def count_error(self, event):
        error = event.get("error") if isinstance(event.get("error"), dict) else {}
        code = _identifier(error.get("code")) or _identifier(error.get("type")) or "unknown"
        self.errors[code] += 1
        return code

    async def upstream_error(self, event):
        code = self.count_error(event)
        error = event.get("error") if isinstance(event.get("error"), dict) else {}
        event_id = error.get("event_id")
        kind = self.sent.pop(event_id, None) if isinstance(event_id, str) else None
        if kind == "note":
            self.notes_role = "user"  # later notes go in as the app's words in a user item
            return
        if kind == "response.create":
            self.requests.pop(event_id, None)
            return
        if kind in {"optional", "tool_output", "session.update"}:
            return
        if code.lower() in FATAL_CODES:
            raise Ended("upstream_error", LINES["upstream"], code="upstream_refused", close=1011, detail=code)
        # One refused request is not a failed call; the phone's client would end the call on any `error`.

    # ------------------------------------------------------------------ limits

    async def watch(self):
        poll = max(0.02, min(0.25, CONFIG.realtime_idle_s / 4, CONFIG.realtime_max_s / 4))
        while True:
            await asyncio.sleep(poll)
            if self.stop is not None:
                raise self.stop
            now = time.monotonic()
            if now - self.began >= CONFIG.realtime_max_s:
                raise Ended("limit", LINES["limit"])
            if now - self.last_phone >= CONFIG.realtime_idle_s:
                raise Ended("idle", LINES["idle"])
            if now - self.last_auth >= AUTH_CHECK_S:
                self.last_auth = now
                if not self.alive():
                    raise Ended("revoked", LINES["revoked"])
            if self.pending_continuation is not None and now - self.quiet_since >= QUIET_BEFORE_CONTINUING_S:
                await self.continue_if_quiet()


async def endpoint(ws):
    header = ws.headers.get("authorization")
    patient = auth.device_patient(header)
    if patient is None:
        await ws.close(1008)  # before accept: the handshake is refused (HTTP 403), as for the speech relay
        return
    await ws.accept()
    token = header.partition(" ")[2]
    ws.state.patient, ws.state.device_token = patient, token
    build = ws.headers.get("x-superline-build", "")
    relay = CallRelay(ws, patient, token, int(build) if build.isdigit() and len(build) <= 6 else 0)
    previous = ACTIVE.get(patient)
    if previous is None and len(ACTIVE) >= CONFIG.realtime_max_sessions:
        await relay.finish(Ended("busy", LINES["busy"], code="realtime_busy", fallback=True))
        return
    ACTIVE[patient] = relay
    if previous is not None:
        previous.request_stop(Ended("replaced", LINES["replaced"]))
        try:
            await asyncio.wait_for(previous.finished.wait(), 3)
        except TimeoutError:
            pass
    await relay.run()
