# 08 · App-facing API, model proxy, web routes

## App API `/app/v1/*` (device token)

| Route | Purpose |
|---|---|
| `GET /app/v1/bootstrap` | First-launch config the app writes into its settings (A1): `{patient: {id, alias}, assistant: {name: "小茵", persona_prompt, greeting}, model: {base_url: "<PUBLIC_BASE>/v1", api_key: "<device token>", main: "deepseek-flash", options: […]}, mcp: {url: "<PUBLIC_BASE>/mcp", bearer: "<device token>", allow_lan_http: true, trust_readonly: true}, pages: {trajectory, memory, foryou}, server_time, today}` |
| `GET /app/v1/page-link?page=trajectory\|memory\|foryou` | `{url}` with a page token (12 h) |
| `GET /app/v1/inbox?since=<msg id>&wait=25` | long-poll; returns `{messages: [Message], server_time}` as soon as any exist, else after `wait` seconds |
| `POST /app/v1/inbox/{id}/ack` | mark delivered/shown |
| `GET /app/v1/cards/{card_id}` | Card JSON (below) |
| `GET /app/v1/proposals/{proposal_id}` | proposal summary for the confirm card: items, dates, times, places, what will happen |
| `GET /app/v1/consents/{trial_id}` | consent summary for starting a per-criterion match |
| `POST /app/v1/confirm` | `{kind: "proposal"\|"trial", ref, decision: "confirm"\|"decline"}` → `{confirm_token}` on confirm. Unknown trial IDs return 404. The model never receives the token. |
| `POST /app/v1/turns` | `{turn: [{role, text, ts}], request_id}` — one finished conversation turn via C1’s `submit_turn_for`. On adapter unavailability the server audits the request and returns HTTP 202 with `memory_unavailable: true`. The same request ID can be retried |
| `POST /app/v1/uploads` | multipart image/PDF upload → `{doc_id}` (for `doc_recognize`) |
| `GET /app/v1/today` | `{server_time, today}` — the app's prompt date (A1 "日期以服务端为准") |

`assistant.greeting` is a patient-facing opening message. The app prefers it when present and can retain its local greeting for older servers.

`Message` (`contracts/schemas/message.schema.json`):

```json
{"id": 77, "created_at": "2026-11-20T08:30:00+08:00", "kind": "lab_result",
 "speak": "化验结果出来了：两项和上次不一样。",
 "prompt_hint": "化验结果已入账（fact 5601–5609）。用 ledger_query 和 baseline 现查后，用两三句话告诉他哪项不一样、和他自己上次比差多少，不下诊断。",
 "card": "card_9f0e1d2c3b4a", "priority": "normal"}
```

Kinds: `lab_result`, `news`, `trial`, `reminder`, `task_receipt`, `scale_due`, `greeting`.
`speak` is a ready sentence the app may insert as 小茵's message immediately; `prompt_hint` is what
the app passes to the model to produce the fuller follow-up (A3 decides which path; both are allowed).
When the scheduler catches up after a time-machine jump or a restart, an unfired reminder with
a due date before the current simulated day is delivered once at low priority as a missed reminder.
Both text fields identify it as missed. Reminders due on the current simulated day follow normal delivery.

`Card` (`contracts/schemas/card.schema.json`): `{card_id, type, title, created_at, data}` with types:

| type | data |
|---|---|
| `chart.recovery` | `{weeks: [...], current: {p50: [...], p10: [...], p90: [...]}, scenario?: {label, p50, p10, p90}, goal_line: 1, start: {week, pads}, note: "估计"}` |
| `confirm.booking` | `{proposal_id, items: [{service, label, date, time, place, prep}], total_on_site_min_est}` |
| `confirm.trial` | `{trial_id, title, what_happens, duration_min_est}` |
| `push.news` | `{item_id, sentences: [3], source: {name, url, date}, disclaimer: "这不是治疗建议"}` |
| `push.trial` | `{trial_id, title, why: [...], unknown: [...], next_step}` |
| `receipt` | `{what, when, where, reminders: [...], booking_id?}` |
| `lab.diff` | `{panel, items: [{name, value, unit, last, baseline, flag}]}` |

## Model proxy `/v1/*` (device token)

OpenAI-compatible: `GET /v1/models`, `POST /v1/chat/completions` (streaming SSE and non-streaming,
tools/tool_choice passed through). The server forwards to DeepSeek
(`https://api.deepseek.com/v1/chat/completions`) with the key from `secrets/deepseek.key`; the
device token is checked and replaced. Allowed models: `deepseek-flash` (default), `deepseek-chat`
alias → `deepseek-flash`. Usage (prompt, completion, cached tokens) is logged per call and
summed per day in `model_calls`; `GET /api/v1/usage` (operator) shows it. The request body limit is
2 MB. Confirmation-token strings matching `cfm_[A-Za-z0-9_-]{32}` are redacted from the outgoing
payload, including tool arguments carried in history. For upstream 4xx/5xx the proxy preserves
the HTTP status, returns a fixed Chinese JSON error, and logs only call metadata. A numeric
`Retry-After` may be forwarded.

## Web routes

| Route | Owner | What |
|---|---|---|
| `/hospital/` … | S1 | 临江医院: 首页、科室和医生、停诊通知、预约（抽血、注射、门诊）、我的预约、检验报告、就诊记录 |
| `/m/trajectory` | S4 | 我的轨迹: recovery curve with the two futures (streams `/m/api/forecast`), compare with similar people, to-do and done |
| `/m/memory` | S4 | 我的记忆: grouped lines with provenance (day + original sentence), edit, forget, restore |
| `/m/foryou` | S4 | 给你看看: pushed news and trials, source links, "以后少推这类" |
| `/m/api/*` | S4 (`superline/pages/`) | page data for the patient, page-token auth (`superline.auth.page_patient`) |
| `/line/` | V1 + V2 | Operator-authenticated Line 星图 (3D) entry with 2D panels. Use `/line/?mode=2d` for flat mode. |
| `/admin/` | S1 | operator console: clock (advance, rate), mint test confirm token, reset 周叔 to the seed, usage |
| `/api/v1/*` | S1/S2/S3/C* | operator data APIs listed in 02, 05, 06 |

Mobile pages: 360–430 px wide, system Chinese font stack, large type (≥ 17 px body) for a 68-year-old,
no external network requests (fonts and libraries vendored), work inside Mika's WebView and a phone browser.
S4's `superline/pages/` owns every patient page and data route under `/m/*`. S1's
`/app/v1/page-link` only issues the signed entry URL.
