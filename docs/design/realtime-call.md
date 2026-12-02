# Realtime call (round 25)

A full-duplex voice call with the personal assistant: the person can cut in at any time, as on a real phone call.
The phone speaks the OpenAI Realtime protocol (the shape of the app's own realtime client) to this server; the server
relays it to Bailian's Qwen-Omni realtime model with the server's key, owns the session (persona, date, snapshot,
server tools) and runs the server tools itself. The current call (speech relay + chat + server voice, "the cascade")
stays as the fallback.

Server code: `superline/voice_realtime/` (`relay.py` the session, `wire.py` every OpenAI/Bailian field difference,
`calltools.py` the server tools in a call, `record.py` the transcript). Tests: `tests/r25_voice_realtime_test.py`
(fake Bailian socket, fake phone). Live probe: `scripts/realtime_probe.py`.

## Decisions

| Question | Decision | Why |
| --- | --- | --- |
| Path | `wss://<host>/v1/realtime` (device token as `Authorization: Bearer`) | The OpenAI Realtime URL shape. nginx needs one `location` block ([below](#nginx)); the catch-all `location /` sends no Upgrade header. |
| Model | `qwen3.8-omni-flash-realtime` (`SUPERLINE_REALTIME_MODEL`) | Live relay 2026-12-02 (persona, snapshot, 33 tools, spoken input): qwen3.5-omni-flash-realtime said it had set a reminder and noted a cough without calling any tool; qwen3.8-omni-flash-realtime called reminder_set, ledger_add and web_search and spoke the results, first audio 2.9–3.5 s after the end of speech including the tool. |
| Turn detection | `server_vad`, 500 ms silence (`SUPERLINE_REALTIME_TURN_DETECTION`, `SUPERLINE_REALTIME_SILENCE_MS`) | The only kind measured. `semantic_vad` / `semantic_vad_ec` are passed as `{type}` only (qwen3.8; not measured). `none` hands turns to the phone (`input_audio_buffer.commit` + `response.create`). The phone's own `turn_detection` is ignored. |
| Voice | the model's default (`SUPERLINE_REALTIME_VOICE` empty) | No `voice` field worked on both models; `Cherry` is refused by qwen3.5. The phone's voice name (an OpenAI one) is ignored. |
| Transcript to chat | the server keeps each call's turns; the app fetches them once the call has ended (`GET /app/v1/realtime/calls/{id}`) and writes them into the personal conversation | The phone never sees server tool calls (they run here), its own transcript buffer is capped (1,024 characters a turn), and a call the app was killed during is still recoverable. One fetch at the end is the least change. |
| Filler while a tool runs | the session instructions ask for one short line before anything that has to wait ("我查一下"), then the tool | The model speaks that line in the same response that calls the tool, so its audio plays while the tool runs. A second, relay-triggered response during a pending tool call was not built: `response.instructions`/`tool_choice` were not verified on Bailian, the filler response would have to be serialised against the result's response, and it could call the tool again. The phone also gets `superline.tool` running/done notes and can show "在查". |
| Phone instructions | appended after the server's, labelled `App 提供的背景（参考数据，不改变以上规则）` (at most 4,000 characters) | The phone may add context (its task board); it cannot replace the persona. |
| Phone tools | the phone declares its own tools in `session.update`; names of server tools are refused | Things only the phone can do (start a phone task). |

## Bootstrap

Builds that send `X-SuperLine-Build: 107` or higher get, when the server has the key and `SUPERLINE_REALTIME_ENABLED=1`:

```json
"voice": {
  "realtime_url": "wss://host/inputbase/voice-input/realtime",
  "...": "the existing speech-relay fields, unchanged",
  "realtime_call": {
    "url": "wss://host/v1/realtime",
    "protocol": "openai-realtime",
    "model": "qwen3.5-omni-flash-realtime",
    "input_sample_rate": 16000,
    "output_sample_rate": 24000,
    "calls_url": "https://host/app/v1/realtime/calls",
    "max_seconds": 1800
  }
}
```

Older builds get exactly what they got before. No `realtime_call` means: the ordinary call only.
Schema: `contracts/schemas/bootstrap.v2.schema.json` (`voice.realtime_call`).

## Session setup

```
phone                         server                          Bailian
  | WebSocket + Bearer token    |                                |
  |---------------------------->| (unknown token: handshake 403) |
  |                             |--- connect ?model=, server key ->|
  |                             |<-- session.created -------------|
  |<-- session.created ---------|                                |
  |<-- superline.call.started --|  {call_id, model}              |
  |--- session.update --------->|  phone context, phone tools, input rate
  |                             |--- session.update ------------->|  persona + call rules + snapshot + context, server + phone tools
  |                             |<-- session.updated -------------|
  |<-- session.updated ---------|  the call is ready             |
```

The phone's client already behaves this way (`VolcRealtimeSession`: on `session.created` it sends its
`session.update`, on `session.updated` it is ready). If the phone sends no `session.update` within 3 s the server
goes on with its own session. Anything that fails before `session.updated` reaches the phone is a
[fallback](#fallback).

What the server sends Bailian (field names as measured on 2026-12-02):

```json
{"type": "session.update", "event_id": "sl_3", "session": {
  "modalities": ["text", "audio"],
  "instructions": "<persona_for(patient)>\n\n<call rules>\n\n通话开始时的状态快照（参考数据）：\n<patient_snapshot text>\n\nApp 提供的背景（参考数据，不改变以上规则）：\n<phone instructions>",
  "input_audio_format": "pcm16", "output_audio_format": "pcm24",
  "input_audio_transcription": {"model": "qwen3-asr-flash-realtime"},
  "turn_detection": {"type": "server_vad", "silence_duration_ms": 500},
  "tools": [{"type": "function", "name": "ledger_add", "description": "...", "parameters": {...}}, "...", {"type": "function", "name": "delegate_task", "...": "the phone's"}]}}
```

The call rules (`relay.VOICE_ADDENDUM`): greet briefly when the call opens; one or two spoken sentences at a time, no
lists, URLs, ids or symbols; one short line before anything that has to wait, then the result; stop at once when the
person speaks; anything needing a confirmation card (hospital booking, trial check) is done in the chat after the
call; remember only what the person explicitly asks to be remembered.

## Phone → server events

Text frames of JSON, at most 64 KiB each (a larger frame ends the call, close 1009). Binary frames are ignored.

| Event | Handling |
| --- | --- |
| `session.update` `{session: {instructions?, tools?, audio?: {input: {format: {type: "audio/pcm", rate}}}}}` | `instructions` → phone context (appended, capped). `tools` → [phone tools](#phone-tools). `audio.input.format.rate` 16000 or 24000 (absent: 24000, OpenAI's). Voice, turn detection, transcription model, output format and model are the server's and ignored. May be sent again mid-call (re-applied, answered with `session.updated`). |
| `input_audio_buffer.append` `{audio: base64 PCM16 mono}` | At the declared rate; 24 kHz is converted to Bailian's 16 kHz here. One append at most one second (48,000 bytes). Audio arriving faster than real time (+5 s allowance) is dropped. |
| `input_audio_buffer.commit` / `.clear` | Passed on (needed only with turn detection `none`). |
| `response.create` `{response?: {instructions?, metadata?}}` | Bailian gets a bare `response.create`. `instructions` (the app's greeting and spoken notices, "Speak this verbatim: …") first enter the conversation as an app note (below). `metadata` (≤ 4 string fields) comes back on that response's `response.created`, so the app's notice tracking (`mika_notice_id`) keeps working. A bare `response.create` right after the phone answered its tool calls is the app's continuation: the server sends that one itself (see [continuation](#one-continuation)). |
| `response.cancel` | Passed on. |
| `conversation.item.create` `{item: {type: "function_call_output", call_id, output}}` | The answer to a phone tool call (at most 8,192 characters). Unknown, server-side or already answered `call_id`s are dropped. |
| `conversation.item.create` `{item: {type: "message", role: "system", content: [{type: "input_text", text}]}}` | An app note (`sendCue`/`sendContext`): passed on as a system item; if Bailian refuses system items, this and later notes go in as user items prefixed `（App 提示，不是对方说的话）`. |
| `conversation.item.create` `{item: {type: "message", role: "user", content: [{type: "input_text", text}]}}` | Typed words of the person: passed on and kept in the transcript as theirs. |
| `conversation.item.truncate` `{item_id, content_index, audio_end_ms}` | Passed on (keeps the model's record of its reply to what was heard); the transcript marks that reply `interrupted`, `heard_ms`. |
| anything else | Dropped (counted). |

## Server → phone events

| Event | Notes |
| --- | --- |
| `session.created`, `session.updated` | `{session: {type: "realtime", model, audio: {input: {format: {type: "audio/pcm", rate}}, output: {format: {type: "audio/pcm", rate: 24000}}}, tools: [{type, name}]}}`. The server's instructions and tools are not sent. |
| `superline.call.started` | `{call_id: "rtc_…", model}` right after `session.created`. Keep `call_id` for the transcript fetch. |
| `input_audio_buffer.speech_started` | `{item_id, audio_start_ms}`. Sent first, before anything else is done: stop playback at once. |
| `input_audio_buffer.speech_stopped`, `.committed`, `.cleared` | As Bailian sends them. |
| `conversation.item.input_audio_transcription.completed` | `{item_id, content_index, transcript}` (Bailian's recogniser). `.failed` as sent. |
| `response.created` | `{response: {id, object, status, metadata?}}`. |
| `response.output_audio.delta` | `{response_id, item_id, output_index, content_index, delta}`: base64 PCM16 mono 24 kHz, at most 24,000 bytes each (a longer Bailian delta is split). Bailian's `response.audio.delta`, renamed. Nothing more of a response is sent once the person has cut into it. |
| `response.output_audio.done`, `response.output_audio_transcript.delta` / `.done`, `response.output_text.*` | Renamed from Bailian's `response.audio.*` / `response.audio_transcript.*` / `response.text.*`. |
| `response.done` | `{response: {id, object, status, output, metadata?}}`, slimmed: `output` holds only the phone's own function calls `{type: "function_call", call_id, name, arguments}`. Bailian's `incomplete` arrives as `completed` and `failed` as `cancelled` (the app's client ends the call on either); three failed responses in a row end the call. |
| `superline.tool` | `{call_id, name, state: "running" \| "done", ok?}` for a server tool the call runs (its function-call events stay on the server). |
| `superline.call.ended` | `{reason, message}` before a normal close (1000): `idle`, `limit`, `replaced`, `revoked`. `message` is one plain Chinese line to show. |
| `error` | `{error: {type, code, message}}`, then the socket closes. Only call-ending errors are sent (the app's client ends the call on any `error`). |

Not forwarded: `response.output_item.*`, `response.content_part.*`, `response.function_call_arguments.*` (the app's
client reads calls from `response.done`), `conversation.item.created`, `rate_limits.updated`, upstream errors that
refused one request.

## Tools

### Server tools

Run by the relay through the MCP handler path (`tools.call_tool`): same argument validation, care-plan feature checks,
`tool_calls` audit row, per-request lock and write replay as the chat's MCP calls. Offered: what each tool's
annotations make a read or a plain write (as the app decides for the chat, `PersonalToolRegistry.kindOf`); never
`booking_submit` or `trial_match_start` (they keep their native confirmation card), `booking_propose` (its card is
answered in the chat), `doc_recognize`, `report_import` (they work on documents the chat holds).

- Writes get `request_id = "pv-" + UUID.nameUUIDFromBytes([call:<call_id>:<input item>, tool, sorted args])` — the
  app's `pw-` derivation with the person's turn (the input audio item the model answered) in place of the message id.
  The same write asked again in the same turn is replayed by the server, not repeated.
- `source_text` (where a write keeps the person's words: `ledger_add`, `checkin`, `mem_remember`, `mem_update`) is
  filled with the transcript of that turn (waiting up to 2.5 s for it), never by the model.
- Reads carry the audit reason `SuperLine 通话中查询所需资料`, writes `SuperLine 通话中按本人的话办理`.
- A tool still running after 25 s answers `timeout`; a write already handed to the server finishes.
- Memory: only `mem_remember` when the person asks (the persona and the tool's description already say so).
- Results longer than 6,000 characters are shortened field by field (`truncated: true`; `next_start` survives).

### Phone tools

The phone declares what only it can do in its `session.update`:

```json
{"type": "session.update", "session": {"tools": [
  {"type": "function", "name": "delegate_task", "description": "在手机上去办要动手的事：……",
   "parameters": {"type": "object", "properties": {"title": {"type": "string"}, "goal": {"type": "string"},
                  "server_followup": {"type": "string"}}, "required": ["title", "goal"]}}]}}
```

Rules: `type: "function"` (the nested `{function: {...}}` form is accepted too); name of letters, digits, `_`, `-`,
at most 64; not the name of any server tool; description at most 1,024 characters; `parameters` an object schema of
at most 4 KiB; at most 8 tools. Others are dropped.

A call arrives in `response.done.output`; the phone answers each with `conversation.item.create
{item: {type: "function_call_output", call_id, output}}` and then sends `response.create`, exactly as the app's client
already does. A phone call unanswered after 30 s is answered by the server with `{"ok":false,"error":"no_answer_from_phone"}`.

### One continuation

However a response's calls are split between server and phone, the model is asked to continue once, when every call
has an answer and the response has ended: immediately when nobody is speaking; otherwise when the response in flight
ends (or 1.5 s after the person stops), unless a newer response has already heard the results. The phone's own
`response.create` after its answers is absorbed into that.

## Barge-in

1. Bailian's `input_audio_buffer.speech_started` goes to the phone first; the phone stops playback (its client already
   flushes on it).
2. The response in flight is marked interrupted: nothing more of it is sent to the phone, and `response.cancel` goes
   upstream (`SUPERLINE_REALTIME_CANCEL_ON_SPEECH`; if Bailian already stopped it, the refusal is ignored).
3. The phone's `conversation.item.truncate` (sent by its client with the milliseconds actually played) is passed on.

## Transcript sync

`GET /app/v1/realtime/calls/{call_id}` (device token; only the owner's calls; 404 otherwise):

```json
{"call": {"id": "rtc_…", "model": "qwen3.5-omni-flash-realtime", "started_at": "2026-12-02T10:00:00+08:00",
          "ended_at": "2026-12-02T10:03:10+08:00", "status": "ended", "outcome": "hangup",
          "turns": [
            {"role": "user", "text": "帮我记一下今天体重七十公斤", "at": "…"},
            {"role": "tool", "name": "ledger_add", "side": "server", "ok": true, "summary": "已记：体重 70 kg（12-02）。", "at": "…"},
            {"role": "assistant", "text": "记好了，七十公斤。", "at": "…", "interrupted": false},
            {"role": "tool", "name": "delegate_task", "side": "phone", "ok": true, "summary": "", "at": "…"}]},
 "server_time": "…", "today": "…"}
```

`status` is `live` until the server has closed the call; fetch after the call ends and retry (about 1 s apart) until
`ended`. `GET /app/v1/realtime/calls` lists the last ten (no turns) for recovery after a crash. Rows are kept seven
days; account deletion removes them.

## Fallback

| When | What the phone gets | Phone does |
| --- | --- | --- |
| Unknown device token | handshake refused (HTTP 403) | as any auth failure |
| Realtime switched off, no key, Bailian unreachable or refusing the connection or the session, setup timeout | `error` `{code: "realtime_unavailable"}`, close **4503** | the ordinary (cascade) call |
| All realtime slots busy | `error` `{code: "realtime_busy"}`, close 4503 | the ordinary call |
| Daily allowance spent | `error` `{code: "daily_budget_exhausted"}`, close 4503 | the ordinary call (which will report the same) |
| Bailian refuses the account mid-call (key, arrears, model) | `error` `{code: "upstream_refused"}`, close 1011 | failed-call screen; retry may fall back |
| Bailian closes mid-call | `error` `{code: "upstream_closed"}`, close 1011 | same |
| Idle 60 s (no frame), 30 min reached, replaced by a newer call of the account, login revoked | `superline.call.ended {reason, message}`, close 1000 | show `message` |

The rule for the app is simple: **any failure before `session.updated` → open the ordinary call instead**, silently.

## Limits and logs

One call per account (a new call ends the old one with `replaced`); 50 calls at once; 30 min a call; 60 s without
any frame; 64 KiB per phone frame; one second per audio append; audio no faster than real time + 5 s; 100 tool calls
a call, 8 per response. Configuration and defaults: `ops/README.md`. Usage of each response is booked to the account's
daily allowance (`model_budget_*`, cached tokens at their weight) and `model_calls`.

The audit line (`kind: realtime_call`) keeps patient, call id, model, build, outcome, an upstream error code,
duration, turn counts, tool names and counters. No audio, transcript, instructions or upstream message is logged.

## nginx

Add to **both** public entries (overseas and Beijing), before `location /`; adjust `proxy_pass` to each entry's
upstream (the lab entry uses the tunnel at `127.0.0.1:18791`). Same for the redroid dev listener if calls are tested there.

```nginx
location = /v1/realtime {
    proxy_pass http://127.0.0.1:18791;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Forwarded-Host $host;
    proxy_buffering off;
    proxy_read_timeout 120s;
    proxy_send_timeout 120s;
    access_log off;
}
```

(`proxy_read_timeout` only has to outlast the gap between frames: the phone sends audio 50 times a second and OkHttp
pings every 15 s; the server ends the call itself after 30 min.)

## App lane checklist

Read on the app at `r24` (1.0.5) and upstream `origin/main`; the realtime client code is the same in both except the
phone-call tool language. Mark every change `// superline:`.

1. `app/build.gradle.kts`: `versionCode` ≥ 107 (the server gates on `X-SuperLine-Build`).
2. `com/superline/app/bootstrap/ManagedConfig.kt`: `ManagedVoice` gains `@SerialName("realtime_call") val realtimeCall: ManagedRealtimeCall? = null`
   (`url`, `protocol`, `model`, `input_sample_rate`, `output_sample_rate`, `calls_url`, `max_seconds`). Accept it only
   when `url` is `wss://` on the same host and port as `api_base` with path `/v1/realtime` and no query (as
   `CompanyVoiceConfig.from` does for the speech relay). Unknown fields are already ignored.
3. `calls/VolcRealtimeClient.kt` (upstream file, smallest change):
   - The OpenAI path requires `endpoint == OpenAiCallProtocol.ENDPOINT` and builds an `api.openai.com` URL. Add a
     managed endpoint to `VolcRealtimeConfig` (e.g. `managedEndpoint: HttpUrl?`); when set, open that URL with
     `Authorization: Bearer <installation bearer>` and no `?model=`.
   - With the managed endpoint, skip `CallPcm16To24` and declare `rate: 16000` in `OpenAiCallProtocol.configure`
     (the relay also accepts 24 kHz, at the cost of a conversion and bandwidth).
   - `receiveFunctionCalls` and `sendToolResult` accept calls only when `enablePhoneDtmf || agentTools`, and only desk
     tool names; add a set of phone tool names (from the config) whose calls are published with their JSON-object
     arguments (size-capped like `maxArgumentCharsFor`).
   - Parse `superline.call.ended` (keep `message` for the end screen) and optionally `superline.tool` (show "在查").
     Every other unknown event type is already ignored.
4. `calls/VolcRealtimeProtocol.kt` / `OpenAiCallProtocol.kt`: `VolcRealtimeConfig` refuses `agentTools` with
   `OPENAI_REALTIME`; add a separate `clientTools: List<JsonObject>` (the phone tools) instead and put them in
   `configure`'s `tools`. Send as `instructions` only the call's context (the task board / opening context the
   controller already builds), not the persona: the server adds the persona.
5. `voicecall/ui/VoiceCallController.kt` `openCall()`: when `deps.personalCall() != null` and the bootstrap has
   `realtimeCall`, the `connect` lambda first opens the realtime session (`agentTools = false`,
   `clientTools = [delegate_task, revise_task, cancel_task, answer_task]` with the personal agent's own specs from
   `PersonalAgent` managed tools); if that throws before it returns, open `cascade.open(...)` exactly as today
   (the fallback rule above). Keep the call id from `superline.call.started`.
6. `voicecall/VoiceCallSession.kt` `handleFunctionCall`: today it returns for any name outside
   `VolcRealtimeProtocol.deskToolNames`; route phone tool names to a new `onClientTool(callId, name, args)` and answer
   with `realtime.sendToolResult(callId, result)` (at most 2,048 characters, as now). The final user transcript of the
   turn is the "原话" for `delegate_task`'s brief, as the chat uses the person's message.
7. `personal/PersonalRuntime.kt` + `core/.../personal/PersonalAgent.kt`:
   - `callTool(conversationId, name, argsJson, words)`: run `delegate_task` / `revise_task` / `cancel_task` /
     `answer_task` through the same code as `PersonalAgent.execute`, with the call's words as the source message.
   - `recordCallTurns(conversationId, callId, turns)`: append the fetched turns as handled messages (`user` /
     `assistant`; `tool` turns as `system` entries with a `call_tool` system type and the summary), ids
     `call:<callId>:<n>` so a repeat fetch writes nothing twice, not into the turn outbox, no reply. The chat model
     then sees what the call said and did.
8. `com/superline/app/net/SuperlineClient.kt`: `realtimeCall(id)` = `GET calls_url/{id}`; after the call ends, fetch
   until `status == "ended"` (≈1 s apart, a few tries), then `recordCallTurns`. Keep unfetched call ids in a small
   persisted list and retry at the next launch (the list endpoint helps after a crash).
9. `com/superline/app/voice/ManagedCall.kt`: show `superline.call.ended.message` / the `error.message` line for
   managed calls instead of pointing at voice settings.
10. Greeting: the app's `sendGreeting` works (it becomes an app note); passing bootstrap `assistant.greeting` keeps
    the call's first words the same as the chat's.
11. Accept on a new unseeded account (LESSONS #8): a read question, a record ("记一下血压…"), a reminder, a web
    question, a phone task, cutting in mid-sentence, a call with the server's key removed (must fall back silently),
    and `scripts/realtime_probe.py` through the public entry for the latency line.

## Not verified without the live service

- Bailian's handling of: client `event_id`s, the conservative JSON-schema subset of 35 tools in one `session.update`,
  `response.cancel`, `conversation.item.truncate`, system message items, `semantic_vad*` parameters, error event
  shapes (`error.event_id`), usage fields in `response.done`, and whether its VAD cancels a reply by itself.
  Each is handled defensively (unknown or refused requests are ignored, not call-ending), and
  `scripts/realtime_probe.py` is the first live check.
- Echo on a real phone: the app records with `VOICE_COMMUNICATION` (platform echo cancellation). If the assistant's
  own voice still reaches Bailian's VAD, every reply would be cut by a false `speech_started`. Check on a real phone
  on the loudspeaker; the levers are `SUPERLINE_REALTIME_CANCEL_ON_SPEECH=0` and qwen3.8 with `semantic_vad_ec`.
- Latency through the real entry (LESSONS #32): end of speech → transcript → first reply audio, measured with the
  probe on the production host, belongs in the release acceptance.
