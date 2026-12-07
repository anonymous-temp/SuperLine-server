# 04 · MCP tools

## Transport

- Endpoint `POST /mcp`, MCP Streamable HTTP with **JSON responses** (no SSE needed), protocol
  versions accepted: `2025-03-26` (what Mika sends) and `2025-06-18`. Methods: `initialize`,
  `notifications/initialized`, `tools/list`, `tools/call`, `ping`. `GET /mcp` → 405.
- Auth: `Authorization: Bearer <device token>`; the patient is the token's patient. Tools never take
  a patient id from the model.
- Mika adds an extra `reason` string argument to every call: accept and log it, never fail on it.
  Unknown extra arguments are ignored and listed in the result's `warnings`.
- **Tool names are ≤ 22 characters** (Mika hashes longer names and then shows the hash).
- The catalogue is `contracts/tools.json` — the server serves exactly those tools (name, title,
  description, inputSchema, annotations) from that file; handlers are looked up by name.
  `tests/test_contracts.py` checks the file; S1 adds a test that `tools/list` equals the file.
- Annotations: read tools `readOnlyHint: true`; writes `readOnlyHint: false`; submissions also
  `destructiveHint: true` and the custom `"x-superline-confirm": true` — the app (A2) must show a
  confirm card before calling any tool with `x-superline-confirm` and inject the confirm token.

## Result envelope (every tool)

`tools/call` returns MCP `content: [{type: "text", text: <JSON string>}]` plus `structuredContent`
with the same object, and `isError: true` on errors. The object:

```json
{
  "ok": true,
  "server_time": "2026-11-18T09:02:11+08:00",
  "today": "2026-11-18",
  "as_of": "2026-11-18T09:02:11+08:00",
  "data": { },
  "say": "一句给小茵的提示（可选）",
  "card": "card_a1b2c3d4e5f6",
  "warnings": []
}
```

Errors: `{"ok": false, "server_time": …, "today": …, "error": {"code": "…", "message": "中文说明", "retry": false}}`.
Codes: `invalid_argument`, `invalid_point`, `invalid_value`, `future_observation`, `already_recorded`
(not an error: `ok: true`, `data.status = "already_recorded"`), `confirm_required`, `confirm_invalid`,
`confirm_expired`, `not_found`, `unavailable` (an upstream such as the platform is down — the message
says plainly "现在取不到"), `rate_limited`, and `internal` (unexpected server failure).

Rules that every handler follows:

- **Writes carry `request_id`** (required in the schema). Reuse it for the same tool and arguments
  only. The server hashes the accepted arguments other than `request_id` with object keys sorted.
  Ignored extra arguments and the transport-only `reason` do not affect the hash. A reason defined
  as a tool argument (such as the reason for a ledger correction) and an injected confirm token
  do affect it. A matching replay has `duplicate: true` and retains the first `as_of` value.
  `server_time` and `today` still describe the current response.
- **Observation dates.** For `checkin`, `scale_submit` and `ledger_add`, fill `observed_at` with the
  date the patient says. Omit it when no date was given to record today's server date. For check-ins
  and single facts, a leading ISO date or an unambiguous term such as 昨天, 昨晚 or 前天 in
  An absent `observed_at` means today; the model fills the date from what the patient said (the date
  table is in its context) and the server never parses the patient's words for a day. A correction without a new
  date retains the original date. An uploaded report uses its sampling date. All these dated
  fact-write receipts, including `already_recorded`, return `data.observed_at` and name that day
  in `say`.
- **Numbers are always fresh.** Any result containing a number the patient may be told includes
  `as_of`; the descriptions tell the model to call the tool again rather than reuse numbers from
  earlier turns. Results are never cut to a character budget (R18): the app's MCP client keeps long
  results whole and the model's window is 1,000,000 tokens. Results are compact by design (summaries,
  not raw sample arrays), and a list that could grow without bound is paged explicitly (`next_cursor`).
- **Language judgement is the model's (R18).** No tool decides what a person meant from words: the
  category of a memory, how he wants to be addressed (`mem_remember.address_as`), which remembered line
  he means (exact `line_id`, else `status: choose` with all candidates), warning signs in a symptom
  (`symptom_triage.red_flags`, `temperature_c`, `course`) and the day of an observation are fields the
  model fills. Code checks only ids, ISO dates, numbers, units and enums.
- Forecast responses keep `estimate: true` in MCP structured content. The model reads the text
  content, which explains the scenario and uses plain-language messages for missing inputs.
- `card` (optional) is a card id the model may show by writing a fenced block
  ```` ```superline-card card_a1b2c3d4e5f6``` ```` on its own line; the app renders it (A3); stock Mika
  shows it as text, which is acceptable before A3.
- A write that changes the patient's state publishes an event and, when it changes a forecast,
  `system.forecast`.

## Catalogue (summary; the authoritative definitions are in `contracts/tools.json`)

| Group | Tool | R/W | What it does |
|---|---|---|---|
| ledger | `ledger_add` | W | record one fact (point, value, observed_at, source_text) |
| ledger | `ledger_query` | R | facts of one point or a group, newest first, with dates and sources |
| ledger | `ledger_correct` | W | supersede a wrong fact with a corrected one |
| ledger | `ledger_timeline` | R | the course of illness for a date range |
| ledger | `doc_recognize` | W | read a lab-report image/PDF already uploaded to the server (by `doc_id`), propose facts; `commit: true` records them |
| care | `checkin` | W | dated check-in: pads, nocturia, training sets, free-text symptoms; returns date and due scales |
| care | `scale_due` | R | which questionnaires are due and their items |
| care | `scale_submit` | W | submit answers of one questionnaire (ICIQ / EPIC26 / SSRS / PFMT) |
| care | `status_read` | R | current status: level, last values, next injection, next visit, beacons |
| care | `condition_record` | W | record the reported disease, current regimen and its confirmed ISO start date. `spec_id` is a shipped disease id or `other` |
| care | `course_map` | R | the course map (docs/design/course-map.md): stations behind from the record, now from the forecast engine (goal shares at the spec's `course.horizons_weeks`), next stations (follow-up dates, early-warning thresholds, the person's plan), branches (cited guideline passages, recruiting trials, questions to ask) and `missing`; the model's text copy leaves out curves, recorded series and page actions |
| care | `forecast` | R | recovery forecast, optionally under a what-if (`pfmt_sets_per_day`); returns summary + card. For “what happens next” the description sends the model to `course_map` |
| care | `baseline` | R | his own usual level for one indicator |
| care | `peers_compare` | R | how similar patients went; his position among them |
| care | `symptom_triage` | R | rule-based urgency of a symptom: call 120 / go now / see a doctor / self-care; without a warning sign the reply answers the question first; never a diagnosis |
| schedule | `sched_constraints` | R | rules and windows: injection cycle, fasting for blood tests, clinic hours, his preferences |
| schedule | `sched_rollout` | R | simulate routes for a date (1,000 samples per route), recommend one |
| schedule | `booking_propose` | W | hold slots at 临江医院 and create a proposal; returns `proposal_id` and a confirm card |
| schedule | `booking_submit` | W ✋ | submit a proposal; requires `confirm_token` (never from the model — the app injects it) |
| schedule | `reminder_set` | W | set a reminder delivered by the app inbox (and optionally the phone's clock app by the agent) |
| memory | `mem_open` | R | the opening context: who he is, how to address him, standing preferences |
| memory | `mem_remember` | W | remember one line he asked to be remembered |
| memory | `mem_recall` | R | search what was remembered |
| memory | `mem_forget` | W | forget a line (restorable); by `line_id` or by a described `text`. Several close matches forget nothing and return `status: ambiguous` with `candidates` (ask which); no match is `not_found`. The receipt carries the forgotten `text` and `original` so the app can stop repeating it |
| memory | `mem_update` | W | change one line to a new value in one step (`text`/`line_id` to find it, `old_value`+`new_value` or `new_text`); the new line is written before the old one is let go and a failed write restores the old one. Same `ambiguous` / `not_found` rules; success is `status: updated` |
| memory | `mem_list` | R | list remembered lines grouped 关于我 / 我的习惯 / 我在办的事 |
| news | `news_search` | R | search frontier items relevant to him (already filtered and rewritten) |
| news | `news_for_me` | R | today's push or items relevant to the current record, with dates and source links |
| news | `news_feedback` | W | "少推点" / "这类不看" → stored as a preference |
| trials | `trial_prescreen` | R | trials he may fit by structured criteria (fast), with what is unknown |
| trials | `trial_match_start` | W ✋ | start a per-criterion match on the platform for one trial; requires `confirm_token` (his consent) |
| trials | `trial_match_result` | R | status and verdicts of his match runs |
| knowledge | `kb_literature` | R | literature search (EviMed search API) |
| knowledge | `kb_guideline` | R | guideline search |
| knowledge | `kb_label` | R | drug label (说明书) lookup |
| knowledge | `kb_insurance` | R | whether a drug is on the national reimbursement list, its category and payment limits, from the public web through DeepSeek's search with the server's key (site and date on every result; `web_read` opens a result). The optional region is added to the query. The label index's insurance field was dropped on 2026-12-02: it held a storage line for osimertinib. |
| knowledge | `web_search` | R | open-web search through DeepSeek's Search API with the server's key: title, address, site, day and lead of each result (`query` at most 128 characters, `limit` 1–10). |
| knowledge | `web_read` | R | the text of one public page through DeepSeek's Fetch API, 8,000 characters a call; `next_start` continues a long page. The argument is `page`, not `url`: installed apps leave a server tool with a `url` argument out of the conversation. |
| clock | `today` | R | server date and time, his next events — the model calls this when unsure of the date |

✋ = `x-superline-confirm`.

## Confirmation (two gates)

1. **App gate (A2).** Before calling a ✋ tool the app fetches `GET /app/v1/proposals/{id}` (or
   `/app/v1/consents/{trial_id}`), shows a native confirm card, and only on the patient's tap calls
   `POST /app/v1/confirm` → `{confirm_token}`; it then calls the tool with `confirm_token` injected.
   The token never enters the model's context.
2. **Server gate (S1).** ✋ handlers reject a missing/used/expired/mismatched token with
   `confirm_required` / `confirm_invalid` / `confirm_expired` and `say` = "请先在 Super-Line 里点确认".
   Tokens: one-time, bound to `(patient, proposal_id | trial_id)`, valid 10 minutes.
   Until A2 exists (stock Mika), the operator can mint a token with `POST /admin/confirm` to test the
   flow; the hospital site's own submit button also requires a token and otherwise shows
   "请在 Super-Line 里确认后提交".

## Fixture walk (`contracts/fixtures/tools-walk.json`)

A recorded sequence of `tools/call` requests and expected result shapes covering the four flows of
the plan (check-in + due scale, booking with confirm, lab result + forecast, what-if). S1's replay
test must pass it; T2 grows it.

## Handler registry (S1 provides; C1–C3 register their groups)

```python
# superline/tools/registry.py
@dataclass
class ToolContext:
    patient: str              # from the device token
    request_id: str | None    # args["request_id"] for writes
    reason: str | None        # Mika's extra argument, logged only

class ToolError(Exception):
    def __init__(self, code: str, message: str, retry: bool = False): ...

def register(name: str, handler) -> None
# handler: async def handler(ctx: ToolContext, args: dict) -> dict
#   returns {"data": {...}, "say"?: str, "card"?: "card_…", "as_of"?: iso, "warnings"?: [...]}
#   raises ToolError(...) for errors (code from the list above); the transport builds the envelope,
#   adds server_time/today, enforces request-id idempotency for writes.
```

Each group exports a `HANDLERS` mapping. During route assembly the transport imports
`tools.memory`, `tools.news` and `tools.trials`, registers every mapping with
`registry.register`, and checks the complete handler set against the catalogue.
The transport continues to support S1's `tools.register(name, handler)` with a patient ID
as its first handler argument.

Both gated handlers call `superline.appapi.confirmations.consume(patient, kind, ref, token, *, conn=None)`.
A successful call consumes the token once. A rejection raises a structured error with code
`confirm_required`, `confirm_invalid` or `confirm_expired`. Booking passes its open SQLite
transaction. Trial matching consumes the credential before starting a job. The transport checks
the request-id cache before invoking a write handler.

Cards are created with `superline.appapi.cards.create(patient, type, title, data) -> card_id`.
Inbox messages use `superline.appapi.inbox.post(patient, kind, speak, prompt_hint, *, card=None,
priority="normal", due_at=None) -> id`. Both accept a keyword-only `conn` for transactional delivery.

### Patient condition and care features

`condition_record` writes the caller's current condition in an idempotent transaction. The model selects
the spec from the patient's own account of their condition and current treatment. Repeating the same
spec with additional fields completes that record. Changing the regimen drops the prior start date
unless the new date is supplied. Changing the spec clears the prior condition details. Existing
operator profiles still select the model until the patient records their condition.

The active spec's `care` block controls check-in fields, scales, skills and legacy snapshot aliases.
An explicit `other` yields `reason: "unavailable"` for prediction and comparison. A supported
condition with missing required inputs yields `reason: "missing_input"` and names those inputs.
