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

## Accounts and sign-in

Every installation makes its own device token (`sl2.` + 64 hex) and sends it as `Authorization: Bearer` on every call
below except `GET /app/v1/auth/methods`. The token is the installation's identity; an account (patient id) is attached
to it by enrolling, by a recovery code or by a verified mobile number. One installation holds an account at a time;
moving an account to a new installation retires the previous token (its calls answer 401 and its page links stop).
Refusals carry a stable `reason`, often a display-ready Chinese `error`, and `Retry-After` when a limit applies.

| Route | Purpose |
|---|---|
| `GET /app/v1/auth/methods` | No token. `{login: {sms: bool, recovery_code: true}}`. Bootstrap carries the same `login` object. `sms` is false until a text-message provider is configured; the app then shows the 1.0.5 first-run page. |
| `POST /app/v1/enroll` | `{}` → 201 `{patient_id, recovery_code}` for a new account; 200 `{patient_id}` when this token already has one. |
| `POST /app/v1/recover` | `{recovery_code}` → `{patient_id, recovery_code}` (the code rotates); the account moves to this token. |
| `GET` / `POST /app/v1/account/recovery-code` | Read the current code (made once if the account has none) / rotate it. |
| `POST /app/v1/auth/sms/send` | `{phone}` → 200 `{sent: true, resend_after: 60, expires_in: 300}`. Texts a six-digit code. The reply is the same whether or not the number has an account. |
| `POST /app/v1/auth/sms/verify` | `{phone, code}` → `{patient_id, phone: "154****0001"}`. See below. |
| `GET /app/v1/account/phone` | `{phone: "154****0001"}` or `{phone: null}`. |
| `POST /app/v1/account/delete` | `{confirm: true}` → `{status: "pending" \| "deleted"}`; repeat until `deleted`. Removes the number binding with the account. |

`phone` is a mainland mobile number, 11 digits starting 13–19; spaces, dashes, brackets and a `+86`, `0086` or `86`
prefix are accepted. A code is good for 5 minutes, on the installation that asked for it, and dies after 5 wrong tries;
a new code for the same number can be asked for after 60 seconds.

`verify` with the right code makes this installation's account own the number:

| This token | The number | Result |
|---|---|---|
| has no account | belongs to account A | 200, A moves here (the old phone is signed out) |
| has no account | belongs to nobody | 201, a new account under the enrollment limits, number bound |
| has account B | belongs to B | 200 (a repeat) |
| has account B without a number | belongs to nobody | 200, number bound to B (the account page's 「绑定手机号」) |
| has account B | belongs to another account | 409 `phone_bound_elsewhere` |
| has account B with another number | belongs to nobody | 409 `phone_already_set` |
| any | its account is being deleted | 409 `account_deleting` |

The same installation may repeat a successful (or refused) `verify` with the same code for 5 minutes and gets the answer
the rows give then, so a lost reply can be asked again. Unbinding a number is not offered.

| `reason` | Status | When |
|---|---|---|
| `sms_unavailable` | 503 | no provider configured, or the phone key is missing while numbers depend on it |
| `invalid_installation` | 401 | the token is retired, deleted, or malformed |
| `invalid_phone` | 400 | not a mainland mobile number |
| `invalid_sms_code` | 401 | wrong, expired, voided, or asked for by another installation |
| `sms_send_failed` | 503 | the provider did not take the message; the number may ask again at once |
| `sms_resend_wait` | 429 | less than 60 s since the last code to this number |
| `sms_number_hour`, `sms_number_day`, `sms_device_hour`, `sms_ip_hour`, `sms_day` | 429 | send limits (ops README) |
| `sms_verify_ip_hour` | 429 | verify attempts from one address |
| `enrollment_*` | 429 / 503 | creating a new account hit the enrollment limits |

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

## Cloud errands (R25, app build 106)

One step of a person's errand can run on a cloud phone (`docs/design/cloud-local-phones.md`). Off unless
`SUPERLINE_CLOUD_ERRANDS=1` (the default) **and** an executor is enrolled (`ops/README.md`, Cloud phone executors).

**Bootstrap.** A person's app that sends `X-SuperLine-Build` ≥ 106 (`CLOUD_MIN_BUILD`) gets `"cloud_errands": {"enabled": true}`
while cloud errands are offered; older builds never see the field. An executor account gets instead
`"executor": {"label", "frame": {"interval_ms": 1000, "max_edge": 480, "quality": 50}}` and `medical_layer.enabled: false`
(no patient tools, pushes or chat turns). Only the server sets `executor`; nothing the person does can.

**Person's routes** (device token of a person; an executor gets 403 `person_only`). A step is visible only to the person who
started it (404 otherwise).

| Route | Purpose |
|---|---|
| `POST /app/v1/errands` | `{request_id, goal, title}` → 201 `{errand}` (200 with the same step when `request_id` was used before). `goal` ≤ 2000 chars is what the chat model passed (the person's request as written for the step); `title` ≤ 40. Refused: 503 `{error: {code: "cloud_unavailable", reason: disabled \| no_executor \| executor_offline \| cloud_busy}}`, 429 `too_many` (3 active steps per person). The app then runs the step on the person's phone and tells the chat model so. |
| `GET /app/v1/errands/{id}?after=<seq>&status=<last seen>&wait=0..20` | `{errand}`; long-poll: returns at once when there are steps after `after` or the status differs from `status`, else after `wait` s. Pure read. |
| `POST /app/v1/errands/{id}/stop` | ends a queued or running step at once (`cancelled`, reason `stopped`) and tells the executor → `{errand}` |
| `POST /app/v1/errands/{id}/watch` | `{watching: bool}` → `{watching, status}`. A heartbeat: frames are relayed for 20 s after it; the app repeats it every 10 s while the small window shows the cloud screen, and sends `false` when it hides. |
| `GET /app/v1/errands/{id}/frame?after=<seq>&wait=0..10` | the newest frame after `after`: 200 `image/jpeg` with `X-Frame-Seq`, or 204 when none came within `wait` s. Only the latest frame of a running step is kept, in memory. |

`errand`: `{id: "err_<16 hex>", title, status, created_at, events: [{seq, at, title}], frame_seq, queue_position? (queued),
reason?, finished_at?, result? (finished), handover? (finished)}`. Statuses: `queued`, `assigned`, `running`, `completed`,
`partial`, `failed`, `cancelled` (identifiers: an app treats them as an interface). Reasons: `stopped`, `time_limit`
(`SUPERLINE_ERRAND_STEP_LIMIT_S`, default 600 s from assignment), `executor_lost` (not claimed within 60 s),
`executor_offline` (queued while no executor was online for 3 min), `executor_removed`, `executor_failed`,
`executor_cancelled`. The executor is never named.

`handover`: `{summary, found: [{title, detail?, link?}] (≤ 10), continue: {app?, link?, path?}}` — what the cloud step found and
where the person's phone goes on (an app link, a web page of the same service, or a path to follow). The server checks types,
lengths and link schemes (`scheme://…`; `javascript`, `file`, `content`, `data`, `intent`, `about`, `blob`, `chrome`,
`android-app` are dropped); the words are the executor model's.

**Executor's routes** (device token of an executor account; a person gets 403 `executor_only`). A step reaches the executor
as an inbox `Message` of kind `errand_step` whose `card` is the errand id (`speak` is a fixed sentence, `prompt_hint` empty).
Only executor accounts ever get this kind; installed person apps reject kinds they do not know.

| Route | Purpose |
|---|---|
| `POST /app/v1/executor/steps/{id}/start` | claims an assigned step (again: the same payload) → `{step: {id, goal, title, brief, limit_s, remaining_s, frame}}`; 409 `not_assigned` when the step is no longer this executor's |
| `GET /app/v1/executor/steps/{id}/control?watching=0\|1&wait=0..20` | `{cancel, watch}`; returns at once when `cancel` is true or `watch` differs from `watching` |
| `POST /app/v1/executor/steps/{id}/events` | `{events: [{title}]}` (≤ 20, titles ≤ 80 chars, a repeat of the last title is dropped, ≤ 300 per step) → `{cancel, watch}` |
| `POST /app/v1/executor/steps/{id}/frame` | body `image/jpeg` ≤ 256 KB → `{cancel, watch, accepted}`; dropped unless someone watches |
| `POST /app/v1/executor/steps/{id}/finish` | `{status: completed\|partial\|failed\|cancelled, result?, handover?}` → `{ok}`. Frees the executor; a step already ended (stopped, over its limit) keeps its status. |

The step payload is all the executor learns: the goal and title the person's chat model wrote, the server's `brief` (the
executor's own notes: no login, payment, codes or identity; stop at the point that needs them; end with the handover object),
the limits and the frame settings. Never the person's id, alias, records, memory, chat or original words. One step per
executor at a time; further steps queue (`queue_position`, at most 5 queued).
