# 02 · Events and the live stream

## Envelope (`contracts/schemas/event.schema.json`)

```json
{
  "id": 918273,
  "sim_time": "2026-11-20T09:14:05+08:00",
  "wall_ms": 1763600045123,
  "kind": "patient.checkin",
  "source": "sim",
  "actor": {"type": "patient", "id": "P000043"},
  "target": {"type": "doctor", "id": "D012345"},
  "data": {"point": "x_pads", "value": 2},
  "text": "P000043 打卡：今天用了 2 片垫",
  "counts": [{"point": "x_pads", "sum": -1, "sumsq": -5, "n": 0}],
  "level": {"from": 3, "to": 2},
  "beacon": null
}
```

| Field | Rule |
|---|---|
| `id` | allocated monotonically by the bus. A transactional producer uses `bus.reserve_id()` before commit and publishes that ID afterwards. A rollback may leave a gap |
| `sim_time` / `wall_ms` | simulated time of the happening / wall clock when published |
| `kind` | one of the table below |
| `source` | `sim` (population engine), `app` (周叔's phone through tools), `replay` (future real data), `system` |
| `actor` / `target` | `{type, id}` with type `patient` / `doctor` / `trial` / `frontier` / `xiaoyin` / `system`; `target` optional |
| `data` | kind-specific, small (< 1 KB) |
| `text` | one Chinese sentence from a template, no model call, follows `00-names.md` (no names except 周叔 when the actor is P000043 and the source is `app`) |
| `counts` | exact portrait counter deltas caused by this event, in the portrait's own semantics (see "Portrait semantics"): choice point `{point, option, delta}`; numeric point `{point, sum, sumsq, n}` deltas. May be empty. |
| `level` | continence level change if any, else omitted |
| `beacon` | `{"kind": "glucose_high" \| "missed_checkins" \| "overdue_visit", "on": true\|false}` when the event raises or clears an attention beacon |

## Kinds

| Kind | Actor → target | `data` |
|---|---|---|
| `patient.checkin` | patient | `{point, value}` (pads, nocturia, pfmt sets…) |
| `patient.scale` | patient | `{scale: "ICIQ"\|"EPIC26"\|"SSRS"\|"PFMT", points: {point_N: value}}` |
| `patient.lab` | patient | `{panel, items: [{point, value, unit, flag}]}` |
| `patient.medication` | patient | `{drug, route: "oral"\|"injection", dose}` |
| `patient.visit` | patient → doctor | `{type: "booked"\|"attended"\|"missed", dept, date}` |
| `patient.adverse` | patient | `{term, grade}` |
| `patient.level` | patient | continence level transition only (also carried in `level`) |
| `doctor.reply` | doctor → patient | `{topic}` |
| `doctor.order_lab` | doctor → patient | `{panel}` |
| `doctor.adjust` | doctor → patient | `{what}` |
| `xiaoyin.memory_add` | xiaoyin → patient | `{line_id, category, text_preview}` (preview ≤ 24 chars) |
| `xiaoyin.memory_forget` | xiaoyin → patient | `{line_id}` |
| `xiaoyin.task_done` | xiaoyin → patient | `{task: "booking"\|"reminder"\|"app_lookup"\|…, receipt_card}` |
| `xiaoyin.news_push` | frontier → patient | `{item_id, title}` (any patient with a registered device) |
| `frontier.publish` | frontier | `{item_id, title, relevant: n, pushed: n}` — potential matches in the population and actual inbox pushes in the poll that first publishes the item |
| `trial.prescreen` | trial | `{trial_id, eligible: n}` (aggregate, one event per prescreen run) |
| `trial.match_result` | trial → patient | `{trial_id, verdict: "eligible"\|"ineligible"\|"uncertain"}` |
| `system.clock` | system | `{from, to, rate}` (time-machine jumps and rate changes) |
| `system.forecast` | system → patient | `{reason}` — a forecast for this patient was recomputed |

Ledger-originated patient events include `data.observed_at`, the observation date or timestamp.
S1 commits pending effects with the facts. S2 journals the live projection under the reserved ID
before publishing its counts and level changes. Undelivered effects are retried on startup and
by the scheduler. SSE reconnection uses the batch sequence.

Simulated patient events must keep per-person consistency (no lab result before diagnosis, no pads
for patients without surgery, etc.); S2 owns the rules.

## Rates

Default simulation: each patient produces on average one event every 2 simulated days → about
2.3 events per wall second at `rate = 1`; doctors add about 10 %. `clock.set_rate(30 | 300)`
multiplies that. A time-machine jump of N days produces the N days' events in a burst; the stream
compresses it (see below) so the star map shows migration over ~3 s of wall time.

## Live stream to the star map: `GET /api/v1/stream` (SSE, operator auth)

- Server sends at most 10 batches per second, event name `batch`, `id:` = batch sequence number.
- Each batch:

```json
{
  "seq": 4411,
  "sim_time": "2026-11-20T09:14:06+08:00",
  "rate": 30,
  "events": [ /* ≤ 200 sampled envelopes; all events whose actor or target is P000043, all xiaoyin.*, frontier.*, trial.* and system.* are always included */ ],
  "dropped": 12,
  "counts": {"point_629": {"约每天一次（3分）": 3}, "point_639": {"sum": -4.0, "sumsq": -20.0, "n": 0}},
  "current": {"point_629": {"每天数次（4分）": -3, "约每天一次（3分）": 3}},
  "levels": [41210, 88231, 120004, 90002, 40553],
  "flows": [[3, 2, 17], [2, 1, 9]],
  "totals": {"patients": 400000, "doctors": 300000, "events_today": 18233, "memory_added_today": 3, "memory_forgotten_today": 0}
}
```

  `counts` = exact sum of all portrait counter deltas of every event in the window (sampled or not) —
  choice points keyed by option, numeric points as `{sum, sumsq, n}` deltas. `current` = deltas of the
  current-value distributions of the key state points (`point_629`, `point_630`, `point_638`,
  `point_643`, `point_646`, `point_716`), each patient counted once by current value. `levels` = current patient count per
  continence level 0–4 (index 5 = unassessed when present). `flows` = `[from, to, n]` level
  transitions in the window. A client that applies every batch's `counts` to the snapshot must equal
  `GET /api/v1/portrait` exactly (S2 acceptance: no drift after one hour at 1,000 events/s).
- Heartbeat comment every 5 s when idle.
- Reconnect: the client sends `Last-Event-ID`; the server keeps the last 600 batches; if the id is
  older, it sends event `reset` and the client must refetch the snapshot.

## Portrait semantics

The portrait follows the sample exactly (`data/seed/portrait.sample.json`, documented in
`data/seed/portrait.fields.md`): for a choice point, an option's `count` is the number of patients who
have had that option at any time (the source is longitudinal, so single-choice counts may sum to more
than `fieldCount`); `fieldCount` is the number of patients with any value. For a numeric point, each
patient contributes their latest value; `mean`, `sd`, `median` are over those values. Live counters
are therefore: choice options only grow (a patient gets a new option the first time they hold it);
numeric `sum/sumsq/n` move both ways as latest values change. Medians are recomputed on request
(`GET /api/v1/portrait`), not streamed. The moving "current" bars use `current` and `levels`.

## Snapshot: `GET /api/v1/snapshot` (operator auth)

`{seq, sim_time, rate, levels, totals, portrait, current, beacons: [{patient, kind, since}], recent_events: [≤100]}`
where `portrait` is in exactly the sample's format (`data/seed/portrait.sample.json`: `updatedAt`,
`totalPatients`, `distributions[]`, `numericStats[]`) recomputed for the current population, and
`seq` is the last batch included. Apply batches with `seq` greater than the snapshot's.
