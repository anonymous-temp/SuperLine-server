# 09 · Round 3 (2026-11-20): Mika whole, medicine as a layer

Owner principle: **every Mika ability stays usable; the medical capability is one separately configured layer on
top, served by the server, and switchable off (off = stock Mika on the managed deepseek-flash model).**
Decided: demo patient stays 周叔 (P000043); model stays `deepseek-flash`. Plan:
`outputs/super-line/Super-Line-整改方案-R3.md` (main checkout). This file overrides older contracts where they differ.

## 1. Bootstrap v2 (`GET /app/v1/bootstrap`)

Everything in v1 stays (old apps keep working). New top-level fields:

```json
{
  "version": 2,
  "clock": {"mode": "real", "server_time": "2026-11-20T10:00:00+08:00", "today": "2026-11-20", "tz": "Asia/Shanghai"},
  "medical_layer": {
    "enabled": true,
    "persona": "<the one persona prompt; also served as assistant.persona_prompt for v1 apps>",
    "skills": [{"name": "lab-report-reading", "description": "…", "content": "<SKILL.md body in Mika skill format>"}],
    "tool_groups": {"records": ["ledger_query", "…"], "booking": ["booking_propose"], "trials": ["…"], "memory": ["…"], "news": ["…"], "overview": ["patient_snapshot", "health_overview"]},
    "quick_actions": [
      {"id": "lab_photo", "label": "拍化验单", "action": "camera"},
      {"id": "checkin", "label": "今天打卡", "action": "fill", "text": "今天打卡："},
      {"id": "booking", "label": "约检查", "action": "fill", "text": "帮我约"},
      {"id": "news", "label": "新进展", "action": "send", "text": "最近有什么和我有关的新进展？"},
      {"id": "trials", "label": "找试验", "action": "send", "text": "有没有适合我的临床试验？"}
    ],
    "pages": [{"id": "trajectory", "title": "我的轨迹"}, {"id": "memory", "title": "我的记忆"}, {"id": "foryou", "title": "给你看看"}],
    "push": {"news_daily_max": 1, "quiet_hours": ["22:00", "07:30"]},
    "snapshot_url": "<PUBLIC_BASE>/app/v1/snapshot"
  },
  "voice": {
    "realtime_url": "wss://app.example.org/inputbase/voice-input/realtime",
    "health_url": "https://app.example.org/inputbase/voice-input/health",
    "language": "zh-CN", "finish_timeout_s": 30
  },
  "documents": {"upload_url": "<PUBLIC_BASE>/app/v1/uploads", "accept": ["image/jpeg", "image/png", "image/webp", "application/pdf", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "text/plain"]}
}
```

- `clock.mode` is `real` for the phone patient. The time machine moves only the star-map simulation; it never changes
  what the phone sees (dates in chat, reminders, frontier windows, pages). `/app/v1/today` follows the same clock.
- Bootstrap adds `clock.date_table`, an array of 14 Chinese display lines beginning on the Shanghai date in
  `clock.today`. Each line has the form `MM-DD 周X（…）`. The week starts on Monday. The first three entries
  include 今天, 明天, or 后天 alongside the week label, so a date such as `11-23 周一（后天、下周一）`
  can be found by either reference. The week label is 本周X, 下周X, or 下下周X. Both existing `today` fields
  remain ISO date strings.
- The voice URLs come only from bootstrap (no default in the APK that could fall back to `.129` or `staic.evimed.com`).
  Since 2026-11-27 the app's socket goes to this server (`/inputbase/voice-input/realtime`), which relays it to the private
  recogniser for live words. Since 2026-12-02 the final text of an utterance is DeepSeek's (`/v1/tools/asr`, about one
  second) with the private model as the fallback; `SUPERLINE_VOICE_FINAL=local` keeps it private.
- The app never calls `documents/extract` itself: uploads go to our server (§5).
- `medical_layer.enabled=false` from the server, or the app's own switch, turns the layer off on the device.

## 2. Cards come from tool results, never from model text

- Any tool result (MCP `structuredContent` or JSON text) may carry `"cards": ["card_…", …]`. After the tool result
  arrives the app fetches `GET /app/v1/cards/{id}` and inserts the card under the current reply. Inbox messages keep
  their single `card` field.
- Prompts never ask the model to write card markers. The app drops any `superline-card …` marker text and any
  unknown marker the model writes anyway; nothing marker-like is ever shown.

## 3. Patient snapshot and health overview

`GET /app/v1/snapshot` (device token) and MCP tool `patient_snapshot` return, in < 300 ms:

```json
{"as_of": "…", "readings": [{"point": "x_cea", "label": "癌胚抗原", "value": 4.6, "unit": "ng/mL", "date": "…", "source": "seed"}],
 "next_injection": {"drug": "…", "date": "…", "source": "injection_schedule|booking", "every_days": 84},
 "scales_due": [{"name": "ICIQ-SF", "due": "2026-11-22"}], "bookings": [{"service": "抽血", "date": "…", "time": "…"}],
 "trial_checks": [{"trial_id": "NCT…", "title": "…", "status": "running|done|failed", "label": "不符合"}],
 "memory": {"address_as": "…", "about": […], "habits": […], "doing": […]}, "text": "<Chinese summary for the prompt>"}
```

R18: `readings` replaces the fixed `pads`/`psa`/`testosterone`/`glucose` keys. It lists every numeric point the
patient has a value for (latest value each, newest first); nothing in code names a disease's indicators.
`next_injection` comes from the patient's profile `injection` interval, `scales_due` from his profile `scales`
(else the questionnaires he has filled), `memory.address_as` from his profile. No field is cut to a length.

Missing values are `null`, never invented. The app puts `text` into the system context of every personal turn
(refresh when older than 60 s or after any write tool). MCP tool `health_overview` answers broad questions
("最近身体情况怎么样") in one call: snapshot + recent trends per category (pads, PSA, testosterone, scales, side
effects) + what is due, each with dates and sources.
The snapshot text inserts all 14 date-table lines immediately after the current Shanghai time, using the same
format as bootstrap. The persona directs the model to look up dates in this table.

## 4. Trial card v2

Served in `/m/api/foryou` `trials[]`, by the trials tools, and as `push.trial` card data:

```json
{"trial_id": "NCT04972669", "registry": "clinicaltrials.gov", "url": "…", "title_zh": "…", "title_en": "…",
 "phase": "…", "design": {"randomized": true, "multicenter": true, "masking": "单盲"},
 "arms": [{"name": "…", "role": "experimental|control", "intervention": "…"}],
 "primary_endpoints": ["…"], "secondary_endpoints": ["…"], "enrollment": 120,
 "start_date": "…", "completion_date": "…", "last_update": "…",
 "sites": [{"name": "…", "city": "…"}], "sponsor": "…", "pi": "…", "contacts": [{"name": "…", "phone": "…", "email": "…"}],
 "recruiting": "招募中", "eligibility": {"inclusion": ["…"], "exclusion": ["…"]},
 "assessment": [{"kind": "inclusion|exclusion", "text": "…", "verdict": "met|not_met|uncertain", "effect": "pass|blocks|unknown", "reason": "…", "needs": "…"}],
 "plain": "<one plain-Chinese line: what it tests, whether he may fit, what is missing>",
 "fit_status": "possible|ineligible|unknown", "missing_fields": ["contacts", "pi"], "match": "<latest platform check, as today>"}
```

A field the registry does not give is `null` and listed in `missing_fields`; pages show 「登记信息未提供」.
`assessment` is our screening per criterion (stored, refreshed when the trial or his record changes); the
platform's per-criterion check (`match`) stays the deeper one. Data refreshes daily from ClinicalTrials.gov API v2,
ChiCTR and EviMed trial search; no 10–20 row cap.

## 5. Upload → recognise → confirm → ledger

1. App: camera / gallery / file → `POST /app/v1/uploads` (multipart `file`, optional `note`).
2. Server: image → single-page PDF → `POST {SUPERLINE_DOCS_BASE}/inputbase/voice-input/documents/extract`
   (PDF/DOCX/TXT go as they are) → text.
3. deepseek-flash turns the text into items `{name, value, unit, ref_range, date, point?}`; code keeps only items
   whose value appears verbatim in the recognised text; unknown names stay unmapped (shown, not written).
4. The server answers `{doc_id, proposal_id, card_id, items, unmatched, elapsed_ms}`; card type `confirm.labs`
   `{proposal_id, items: [{name, value, unit, ref_range, date}], source: {file_name, pages}}`.
5. The app opens the native confirm card. Agree → `POST /app/v1/confirm {kind: "labs", ref: proposal_id,
   decision: "confirm"}` commits the facts in the same request and returns `{receipt: {written, fact_ids}}`;
   decline writes nothing. The model is told the outcome afterwards; it never writes lab values itself.
   The regex extraction path is removed.

## 6. Memory writes

`POST /app/v1/turns` answers 202 at once (`{queued: true}`); the server commits in the background with the write
timeout, exponential backoff and the request id as the idempotency key; stuck turns are re-submitted on start.
The memory page answers from the local mirror at once (`syncing: true`) and refreshes from the platform in the background; the platform's content wins after the sync. Turns are confirmed through the platform's `confirm.path` (URL-encoded; decode before validating). Target: ≥ 95 % of turns committed; `/api/v1/memory/stats` reports queued, accepted, confirmed and readable counts.

Round 3 additions recorded by the commander: lab facts carry `source_kind` `lab` (confirmed report) or `patient_report` (said in chat) or `sim_hospital` (simulated hospital); patient-side tool audit times (`sim_time` kept as the field name) are wall-clock; `today` pages reminders with `reminder_cursor` / `next_reminder_cursor` and reminder inbox messages carry `reminder_id`; `confirm.labs` cards carry per-item `writable`/`reason` and `writable_count`, receipts report `written_items` and `derived_facts`; trial cards add `key_criteria`, `study_type`, translated arms/endpoints and `match.blocks`.

## 6a. Memory readback and repeat trial reviews

The background mirror pull and turn readback each have a 30-second budget, configured at process start
with `SUPERLINE_MEMORY_READ_TIMEOUT` (positive seconds). While the mirror pull is in progress the page
reports `syncing: true`. `mem_open` and `mem_recall` read the mirror first and report
`data.source: "local" | "cloud_verified"`, with patient-facing wording in `say`.

For `trial_match_start`, a completed review for this patient and trial with both the current facts and
criteria versions returns `data.status: "already_current"`, its summary and `finished_at`, and a
`push.trial` result card in `card`. The App displays the result directly. Otherwise a request without a
token returns `awaiting_confirmation` and a `confirm.trial` card. The optional boolean `force` is only
for a patient who insists on running the review again. The App must preserve `force: true` on the
confirmed call with a fresh request ID and the injected token. That call creates a new job and captures
the facts and criteria versions at submission. Patient-facing criteria prefer registry text and use
a numbered inclusion or exclusion label if the source is missing.

## 7. Frontier (给你看看)

`/m/api/foryou` returns `news: [{item_id, title, one_line, source, date, url, relevance, pushed}]` — related items of
the last 30 days by relevance — and `trials: [trial card v2]`. At most one news push per day into the chat,
outside quiet hours.

## 8. Ownership in round 3

| Package | Owns |
|---|---|
| S5 | `superline/clock.py` phone/real split, frontier windows, foryou news API, daily push cap |
| S6 | memory write path, turn queue, memory page source order |
| S7 | trial fetchers, trial store v2, per-criterion screening, trial tools/data |
| S8 | uploads, OCR client, lab structuring, `confirm.labs` |
| S9 | `patient_snapshot`, `health_overview`, `/app/v1/snapshot` |
| S10 | `web/m/*` page redesign |
| M1 | bootstrap v2 serving, `superline/medical/` (persona, skills, quick actions, eval set) |
| A5 | managed-mode gates, medical-layer switch, bootstrap v2 parsing, skills install, native reminders, attachments |
| A6 | personal loop: streaming, parallel tools, thinking off on chat, connection reuse, one prompt, cards from results |
| A7 | composer (voice/text modes, quick actions, camera/＋, read-aloud) |
| A8 | voice protocol adapter for the company service |

Round 3 final additions: the snapshot `text` starts with the current Shanghai date-time and weekday ("现在是 2026-11-20 17:24（星期五）"); `reminder_set` takes `in_minutes` (1–1440) or `at`; `mem_remember` answers `saving` within about 3 s and finishes in the background; lab cards show a neutral display name for machine file names; frontier items group repeated reports (`also_count`) and hide basic/animal/cell research; trial matching tolerates about 5 minutes of polling outages before failing.

## 9. Action receipts

- `reminder_set` returns `id`, `at`, `text`, and `created_at` from the reminder row. For relative requests
  `at - created_at` is the requested interval on a new reminder. Existing or replayed reminders retain their
  original creation time. Legacy cache entries are backfilled from the row when available.
- `mem_remember` retains `status`, `pending`, and `line_id` where applicable. Use `data.save_stage` for
  `saving` (background write), `local_accepted` (the server mirror accepted the statement), or
  `platform_readable` (the mirror has a read-backed platform record, identified by `readable_line_id`).
  An adapter reporting completion can still precede a readable record. A policy refusal such as a ledger fact
  has `save_stage: "not_remembered"`; a capability failure has `ok: false` and
  `error.code: "unavailable"` with `error.stage: "unavailable"`. A cached receipt describes its original
  stage. Obtain a fresh read to check later visibility.
- `booking_propose` answers `awaiting_confirmation` with `proposal_id` and a card reference. A proposal
  replay reflects a later decline, expiry, or submission without reopening the card. `booking_submit`
  reports `submitted`, the same `proposal_id` and the committed `booking_ids`. Booking is atomic.
  If a submission response is lost, inspect the existing proposal through `GET /app/v1/proposals/{id}`
  before issuing another write. Successful confirmation API declines report `status: "declined"`,
  the reference and a corresponding `say`.
- `sched_constraints` returns the queried ISO `data.date` and a Chinese `data.weekday` such as `周一`.
  `booking_propose` returns the ISO `date` and Chinese `weekday` on each item; an unavailable slot
  identifies the rejected date in `error.date` and `error.weekday`. The date and weekday appear together
  as `2026-11-23 周一` in the corresponding user-facing text. For the same service and date at the same
  reservation state and time, rejected-proposal suggestions are a subset of the times in
  `sched_constraints.data.available_times`. Both use remaining capacity after live holds and confirmed
  bookings. A named clinic doctor narrows the suggestions to that doctor's slots.
- Trial start receipts identify the `trial_id`, and carry `job_id` only when a job exists. Read
  `status`, `already` and `historical` together. A failed-to-confirm upstream submission has
  `error.stage: "unknown"` and `error.trial_id`; check current progress before requesting a new job.
  Replaying a declined trial card with the same request ID reports the decline without returning the card.
  Booking and trial cards still need explicit native confirmation.
- Lab confirmation returns its `proposal_id` and `receipt.written_items` / `receipt.fact_ids`.
  The response distinguishes a decline, a partial write, a complete write and an already recorded result.
  `say` describes the observed business outcome. Consumers should derive spoken text from the structured
  evidence for each item. `ok` retains its MCP envelope meaning and `duplicate` identifies request replay.
