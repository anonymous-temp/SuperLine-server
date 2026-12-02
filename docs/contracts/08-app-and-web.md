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

`api_base` in bootstrap gives the configured public app origin, or the request base when the public
app origin is unset. Upload errors include a stable `reason` and display-ready Chinese `message`; a
spent model budget returns HTTP 429 with `daily_budget_exhausted`.

`assistant.greeting` is a patient-facing opening message. The app prefers it when present and can retain its local greeting for older servers.

`Message` (`contracts/schemas/message.schema.json`):

```json
{"id": 77, "created_at": "2026-11-20T08:30:00+08:00", "kind": "lab_result",
 "speak": "化验结果出来了：两项和上次不一样。",
 "prompt_hint": "化验结果已入账（fact 5601–5609）。用 ledger_query 和 baseline 现查后，用“你”直接说明哪项不一样、和上次比差多少，不下诊断。",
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
| `chart.recovery` | `{weeks: [...], current: {p50: [...], p10: [...], p90: [...]}, scenario?: {label, p50, p10, p90}, goal_line: 1, start: {week, pads}, note: "病程推演"}` |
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
16 MiB, sized for DeepSeek's 1,000,000-token window (a full window JSON-escaped is about 8 MiB); the read
timeout per chunk is 600 s for a near-full prefill. The proxy preserves the upstream context limit and reduces the output cap only when necessary to fit the daily quota. Confirmation-token strings matching `cfm_[A-Za-z0-9_-]{32}` are redacted from the outgoing
payload, including tool arguments carried in history. For upstream 4xx/5xx the proxy preserves
the HTTP status, returns a fixed Chinese JSON error, and logs only call metadata. A numeric
`Retry-After` may be forwarded.

## Web routes

| Route | Owner | What |
|---|---|---|
| `/hospital/` … | S1 | 临江医院: 首页、科室和医生、停诊通知、预约（抽血、注射、门诊）、我的预约、检验报告、就诊记录 |
| `/m/trajectory` | S4 | 我的轨迹: opens on the 路线图 (course map, `/m/api/course-map`); the recorded-series chart, compare with similar people, to-do and done below it |
| `/m/memory` | S4 | 我的记忆: grouped lines with provenance (day + original sentence), edit, forget, restore |
| `/m/foryou` | S4 | 给你看看: pushed news and trials, source links, "以后少推这类" |
| `/m/api/*` | S4 (`superline/pages/`) | page data for the patient, page-token auth (`superline.auth.page_patient`) |
| `/line/` | V1 + V2 | Operator-authenticated Line 星图 (3D) entry with 2D panels. Use `/line/?mode=2d` for flat mode. |
| `/admin/` | S1 | operator console: clock (advance, rate), mint test confirm token, reset any patient (optionally from a seed file), usage |
| `POST /admin/patients/{pid}/reseed` | S1 | operator JSON route: `{"seed": "<name>" \| null}` resets any patient and seeds him from `data/seed/patients/<name>.json` |
| `/api/v1/*` | S1/S2/S3/C* | operator data APIs listed in 02, 05, 06 |

Mobile pages: 360–430 px wide, system Chinese font stack, Mika body type (15.5 px) for a 68-year-old,
no external network requests (fonts and libraries vendored), work inside Mika's WebView and a phone browser.
S4's `superline/pages/` owns every patient page and data route under `/m/*`. S1's
`/app/v1/page-link` only issues the signed entry URL.

### Round 5 patient pages

The embedded pages use the Mika 15.5 px body, 16 px page inset, 16 px cards and 52 px
minimum rows. Keep the native title and the three web bottom tabs.

- `GET /m/api/memory` adds `items`, sorted by the most recent write or edit, with
  `{line_id, text, date, said: "you" | "chat", original?, pending}` per active item.
  Treat `line_id` as opaque, including suffixes for clauses in an older compound record.
  `date` is an ISO date or null. A pending item has no edit or forget action. The legacy
  `groups`, `forgotten`, `syncing` and `synced_at` fields remain for transition.
- `POST /m/api/memory/remember` is removed. Chat uses the existing `mem_remember` tool.
  `POST /m/api/memory/edit` requires `line_id` and `text`; omitting `category` preserves
  its current value. Forget returns `result.line_id` and `result.restorable`. Use that
  returned ID with the existing restore route for the six-second undo affordance.
- `GET /m/api/memory` adds `memory_enabled` (default true). Set it with
  `POST /m/api/memory/use` and `{"enabled": false}` or `{"enabled": true}`. Changes
  apply to subsequent chat writes and automatic learning. A disabled `mem_remember`
  returns `data.status: "disabled"` and `data.save_stage: "not_remembered"`.
- `POST /app/v1/turns` accepts optional `action: "delegated" | "booking" | "reminder" | "memory"`
  on a user message or on the turn envelope as a default. These messages are skipped by
  automatic memory learning unless the patient expressly asks to remember them. Older clients
  may omit the field.
- `GET /m/api/foryou` returns at most three items each in `news` and `trials`, and
  `news_more` and `trials_more` are the additional counts. Use `?all=news` or `?all=trials`
  to expand that section. News adds `sentences` alongside `one_line`. Suggestions exclude
  nonrecruiting and ineligible trials. `?trial_id=<registry ID>` reads an individual
  `trial` with its available review and history, even if it does not belong in the feed.
- `GET /m/api/trajectory` adds `labs`, recent dated lab rows with their numeric display
  value in `detail` and unit, reference range when available, and source in `reference`.
  `tasks` remains available for older consumers.
- A successful `booking_submit` returns the existing `confirm.booking` card ID. Its
  state is now `submitted`, with `booking_id`, `booking_ids`, `when`, `where`, and
  `reminders` on the same card. Refresh by card ID and render one card for that ID.
  This request no longer creates a separate `receipt` card.
- A `chart.recovery` card also exposes `p25` and `p75` under `current` and, when
  present, `scenario`. These are the 50% band bounds. The earlier quantiles remain.

### Course map (R25)

- `GET /m/api/course-map` returns the whole map of docs/design/course-map.md (`disease`, `behind`, `now`, `next`,
  `early_signals`, `branches`, `missing`). Every station carries `actions` (`{id, kind: "chat"|"reminder", label}`).
- `POST /m/api/course-map/act` with `{"action": "<id>"}` runs one: a `reminder` goes through the `reminder_set` path
  (09:00 on the due day, or the next 09:00; a fixed request id, so a second tap reports it already set); a `chat`
  action posts an inbox message of an existing kind (`task_receipt`, or `trial` for trial checks) whose `speak` the app
  shows and whose `prompt_hint` the model follows up. The page sends only the action id; the server builds the text.
  An action that is no longer on the map is 404.
- `/m/foryou` reads `?section=trials` and `?trial=<registry id>` so the map's trial options open there.

## Upcoming reminders for local alarms

`GET /app/v1/reminders/upcoming` accepts the installation bearer and returns the account's
unfired reminders from now through seven days ahead, ordered by due time and ID. Both
`reminder_set` and `appointment_record` write to this list.

```json
{
  "reminders": [{"id": 34, "due_at": "2026-11-29T09:30:00+08:00", "title": "预约提醒", "body": "2026-11-29 10:30 · 眼科 · 复诊"}],
  "server_time": "2026-11-28T08:00:00+08:00",
  "today": "2026-11-28"
}
```

The app can use the offset-aware due time to schedule local alarms independently of inbox polling.
The same reminder ID is returned as `reminder_id` by the inbox, so the app can reconcile notifications.
