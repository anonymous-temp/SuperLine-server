# 03 · Ledger

The ledger is the patient's course of illness: one row per fact, append-only, with source and time.
Facts (lab values, medication, scales, check-ins, bookings) live here; habits, preferences, family
situation and how to address him live in the memory capsule (`07-integrations.md`). Never store the
same thing in both.

## Schema (`superline/db_schema.sql`, P0)

```sql
CREATE TABLE facts (
  id           INTEGER PRIMARY KEY,
  patient      TEXT NOT NULL,              -- P000043
  point        TEXT NOT NULL,              -- point_629 | x_pads | …  (superline.points.ALL keys)
  value_json   TEXT NOT NULL,              -- JSON scalar or array (multi-choice)
  observed_at  TEXT NOT NULL,              -- date or datetime the fact is about (+08:00)
  recorded_at  TEXT NOT NULL,              -- simulated time it entered the ledger
  source_kind  TEXT NOT NULL,              -- seed | sim | checkin | scale | lab | doc | booking | medication | correction
  source_ref   TEXT,                       -- utterance id / document id / booking id
  source_text  TEXT,                       -- the patient's own words or the document line (≤ 200 chars)
  request_id   TEXT,                       -- idempotency key of the write
  supersedes   INTEGER REFERENCES facts(id),
  status       TEXT NOT NULL DEFAULT 'active'   -- active | superseded
);
CREATE UNIQUE INDEX facts_request ON facts(patient, request_id) WHERE request_id IS NOT NULL;
CREATE INDEX facts_patient_point ON facts(patient, point, observed_at);
```

Other S1 tables (bookings, proposals, confirm tokens, inbox, cards, tool calls, model calls) and S2
tables (transitions, meta) are defined in the same file; see `08-app-and-web.md` and `06-population.md`.

## Write rules (enforced in `superline.ledger.add_fact`, not only in tools)

1. **Request id.** Every write from a tool carries `request_id`. Matching tool and arguments
   under the same `(patient, request_id)` replay the first result with `"duplicate": true`.
   A different tool or argument hash returns `invalid_argument` ("请求编号已用于另一项操作").
   A successful write and its replay entry are stored together for local ledger mutations.
   Older replay entries without hashes reserve their IDs and return this error on reuse.
2. **Natural-key guard.** Check-ins, scales and lab results deduplicate by patient, point,
   local observation day, and original source group. Check-in points include matching seed rows.
   Lab points include prior lab and legacy `doc` rows. Active corrections keep the original
   source group. A batch with a conflicting point returns `{"status": "already_recorded",
   "existing": {…}, "observed_at": "YYYY-MM-DD"}` without inserting new facts. Use
   `ledger_correct` to append a correction with `supersedes = old.id` and mark the old row
   `superseded`. An upload can be committed once by its `doc_id`. Retry the successful commit
   with the original arguments and request ID to replay its receipt.
3. **No future facts.** `observed_at` later than `clock.now()` is rejected (`future_observation`).
4. **Known points only.** `point` must be in `superline.points.ALL`; values must fit the point
   (option list for choice points, numeric range for numeric points). Unknown → `invalid_point` /
   `invalid_value` with the allowed options in the error.
5. Every successful write publishes an event (`02-events.md`) with `source: "app"` for P000043 and
   calls `population.apply_external(event)` so the population state, the portrait and the star map move.
   Patient-reported lab values use the `lab` source and publish `patient.lab`, including the same
   portrait point mappings as uploaded lab results.

## Extension points (`x_*`, defined in `superline/points.py`)

| Key | Name (Chinese) | Kind | Unit / options |
|---|---|---|---|
| `x_pads` | 当天用垫片数 | number | 片, 0–10 |
| `x_nocturia` | 夜间起夜次数 | number | 次, 0–8 |
| `x_pfmt_sets` | 当天盆底肌训练组数 | number | 组, 0–6 |
| `x_leak_g` | 1 小时尿垫试验漏尿量 | number | g, 0–200 (maps to `point_637`/`point_638` when from a hospital pad test) |
| `x_tpsa` | 总 PSA | number | ng/mL |
| `x_fpsa` | 游离 PSA | number | ng/mL (a free/total ratio label maps to `point_270`, never here) |
| `x_testosterone` | 睾酮 | number | nmol/L |
| `x_glucose` | 空腹血糖（随访） | number | mmol/L (the portrait point is `point_409`; follow-up values also update it) |
| `x_hba1c` | 糖化血红蛋白 | number | % |
| `x_cea` | 癌胚抗原 | number | ng/mL |
| `x_cyfra211` | 细胞角蛋白19片段 | number | ng/mL |
| `x_nse` | 神经元特异性烯醇化酶 | number | ng/mL |
| `x_wbc` | 白细胞计数 | number | ×10⁹/L |
| `x_neut` | 中性粒细胞计数 | number | ×10⁹/L |
| `x_hgb` | 血红蛋白 | number | g/L |
| `x_plt` | 血小板计数 | number | ×10⁹/L |
| `x_injection` | 注射记录 | text | drug + dose |
| `x_booking` | 预约 | text | booking id |
| `x_symptom` | 症状 | text | free text ≤ 80 chars |
| `x_note` | 备注 | text | ≤ 200 chars |
| `x_age` | 年龄 | number | 岁 (seeded from the cohort's `age`) |

## Read API (Python, S1 owns; also exposed to operators as `GET /api/v1/patients/{id}/ledger`)

```python
facts(patient, point=None, since=None, until=None, status="active") -> list[Fact]
timeline(patient, since=None, until=None) -> list[TimelineItem]   # facts + bookings + messages, newest first
latest(patient, point) -> Fact | None
```

`Fact` JSON (`contracts/schemas/fact.schema.json`):

```json
{"id": 5531, "patient": "P000043", "point": "x_pads", "name": "当天用垫片数", "value": 2,
 "observed_at": "2026-11-18", "recorded_at": "2026-11-18T09:02:11+08:00",
 "source_kind": "checkin", "source_text": "今天用了两片垫子", "status": "active", "supersedes": null}
```

## Seeding

- The fabricated calibration cohort (`data/seed/cohort.json`, 100 patients, `P000001`–`P000100`) is
  seeded once as `source_kind = 'seed'`; it is population data, not anyone's demo.
- Demo patients are data: `data/seed/patients/<name>.json` holds a profile (address form, quick actions,
  injection interval, questionnaires, hospital login) and facts dated `days_ago` from the day of seeding.
  `POST /admin/patients/{pid}/reseed {"seed": "<name>"}` (operator) resets any patient id and seeds him
  from that file; `{"seed": null}` only resets. No patient is special in code.
- `scripts/purge_patient.py PID [--db PATH] [--dry-run] [--platform-memory]` deletes every row a patient
  owns, found from the schema (tables with a `patient` column and their `job_id` / `doc_id` children).
- The detail sample (20,000 patients by default, `SUPERLINE_DETAIL_N`) is written by S2 as
  `source_kind = 'sim'` rows, consistent per person.


### Comparator lab values (round 5)

A lab result printed with a comparator (`<0.01`, `>100`, `≤`, `≥`) is written as its bound in `facts.value_json` (a plain number, e.g. `0.01`); the printed text including the comparator is kept in `source_text`, and the proposal item carries `qualifier` (`"<"`, `">"`, `"≤"`, `"≥"`). `≈`/`~` values are not written. Readers that need the comparator read `qualifier` or `source_text`; the value stays a scalar so trends and forecasts keep working.
