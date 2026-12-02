# 06 · Population, engine, layouts, star-map data

## Three layers

| Layer | Size (default env) | Stored | Used for |
|---|---|---|---|
| Full population | 400,000 patients (`SUPERLINE_POP_N`), 300,000 doctors (`SUPERLINE_DOC_N`) | numpy arrays in memory, cached `var/population.npz` | every star, every portrait count, prescreen |
| Detail sample | 20,000 patients (`SUPERLINE_DETAIL_N`, up to 50,000) | dated facts in the ledger (`source_kind='sim'`) | opening a person shows a full course; peers |
| Example + original cohort | 周叔 and the original 100 | ledger (`seed`), live | the phone conversation |

The full population is the original portrait scaled ×4,000: at generation time every option's share
and every numeric point's mean/sd/median match `data/seed/portrait.sample.json` (choice shares
exact to the count after scaling; numeric mean/median within the sample's printed decimals, sd within
5 %). Per-person consistency rules at least as strict as `data/reference/check_cohort.py`, with a pass
rate not lower than the original 100-person cohort's.

## Arrays (S2 internal, but these names are used in exported layouts)

Per patient: `point codes` (int16 per choice point — option index, −1 = empty; multi-choice as a
bitmask column), `numeric values` (float32, NaN = empty), `ever` bitsets for portrait semantics,
`level` (int8, −1 unassessed), `stage`, `metastatic`, `months_since_surgery`, `regimen`, `age`,
`ecog`, `doctor` (int32), hidden `k_recovery` (float32), `adherence` (float32), `engagement` (float32),
`live` (bool — true for P000043; live patients are never simulated, only changed by `apply_external`).

Per doctor: `dept` (泌尿外科, 肿瘤内科, 放疗科, 内分泌科, 全科, 康复科, 检验科, 影像科), `title`
(住院医师, 主治医师, 副主任医师, 主任医师), `n_patients`.

Exported for S3/C3: `population.detail_patient_ids() -> list[str]` (the detail-sample ids, used for peers),
`population.count_relevant(criteria) -> int` (same criteria as prescreen; used by C2 for `frontier.publish.relevant`).

## Engine

- Event generation per patient by a Poisson process at the patient's rate (mean one event per two
  simulated days, scaled by `engagement`), kinds weighted by the patient's state (e.g. no pads
  events without surgery, labs follow orders, injections follow the regimen's cycle).
- Continence level transitions weekly by the S3 transition model (06 ↔ 05), so stars migrate.
- Doctor events: replies, lab orders, adjustments linked to their patients.
- Every event updates arrays and portrait counters incrementally (only the affected counters) and is
  published on the bus. State transitions are persisted in the `transitions` table
  (`event_id, patient, field, old, new, sim_time`) so a restart can restore the live state. A start loads
  `var/population-state.npz` (the restored state at one transitions rowid, `superline/population/state_file.py`)
  and replays only later rows; it equals a replay of the whole table. The weekly drift of course markers is not
  journaled, so a restart drops it, with or without the file.
- Time machine: `clock.on_advance` replays the skipped span in a burst (vectorised where possible),
  publishing events; the stream compresses them.
- Attention beacons: `glucose_high` (fasting glucose ≥ 7.0 or a rise ≥ 1.5 over baseline while on a
  second-generation AR inhibitor), `missed_checkins` (≥ 5 days without a check-in for engaged
  patients), `overdue_visit` (scheduled visit date passed without attendance).

## Layouts — positions are computed on the server, stable by id

Grouping modes: `level` (default: five continence clusters + unassessed), `stage`, `since_surgery`
(0–3, 3–6, 6–12, 12+ months), `regimen`. Doctors cluster by `dept`. Trials are single bright stars;
frontier items lie on a band.

Position of a patient = cluster centre (fixed table per mode) + an offset that is a deterministic
function of the patient number (hash → spherical Gaussian, radius ∝ cube root of cluster size).
Same person, same mode → same place every time. When a person's group changes, the client animates
them from the old to the new position.

## Star-map data API (operator auth)

| Route | Returns |
|---|---|
| `GET /api/v1/layout?mode=level` | JSON: clusters `[{key, label, centre: [x,y,z], radius, count, colour_index}]`, doctor clusters, trial stars `[{trial_id, title, pos}]`, frontier band geometry, beams `[{from, to}]` |
| `GET /api/v1/stars/overview.bin?mode=level` | binary, little-endian: header `u32 magic 0x534C5354 ('SLST'), u32 version 1, u32 count, u32 stride_bytes (=20)`, then per star `f32 x, f32 y, f32 z, u32 patient_number, u8 group, u8 weight, u16 flags`. About 80,000 representative stars (each stands for ≈ 9 patients, `weight` = how many), stratified per cluster; P000043 is always included; beacon patients flagged (`flags & 1`). |
| `GET /api/v1/stars/cluster.bin?mode=level&group=2` | same format, every patient of that cluster (no representatives; ≤ 150,000) |
| `GET /api/v1/doctors/overview.bin` | same format for doctors (≈ 30,000 representatives; `patient_number` = doctor number) |
| `GET /api/v1/patients/{id}` | person card: state, level history, latest facts, doctor, regimen, beacons, memory summary (C1), pushes (C2), trials (C3) |
| `GET /api/v1/patients/{id}/orbit` | the personal-orbit view: memory lines, doctors, drugs, bookings, peers (≤ 12), trials, each with a category for the orbit segment |
| `GET /api/v1/portrait` | full portrait in the sample format (current population) plus `current` distributions |
| `GET /api/v1/attention` | beacons list (≤ 200, newest first) |
| `POST /api/v1/clock` | `{advance_days?: number, rate?: 1\|30\|300}` — time machine (S1 owns the route, S2 reacts through `clock.on_advance`) |

The person card and orbit both expose `memory`, `pushes`, `trials`, `drugs` and `bookings`.
Card memory contains C1's grouped lines and provenance. Card trials contain C3's counts and
match summaries. Orbit memory contains active lines, and orbit trials contain categorized entries.
Drugs include recorded generic names and the most recent injection when known. Bookings come from
the hospital service. A failed section returns `[]`, sets the top-level `unavailable` to true and
adds its name to `unavailable_fields`. Successful empty results stay empty. The operator endpoint
`GET /api/v1/patients/{id}/memory` returns the grouped memory view.

## Prescreen kernel (S2 provides, C3 uses)

`population.prescreen(criteria)` with criteria
`{condition: "prostate_cancer", stage_in?: ["II","III","IV"], metastatic?: bool, prior_prostatectomy?: bool, on_adt?: bool, regimen_any?: [...], age_min?, age_max?, ecog_max?, months_since_surgery_min?, months_since_surgery_max?, exclude_diabetes?: bool}`
→ `{eligible: n, uncertain: n, patients_sample: [≤ 200 ids], unknown_fields: {field: n}, ms}`.
A patient with an unknown value for a criterion is `uncertain`, not eligible. Must run in < 5 s on
400,000 patients (target < 300 ms, vectorised).
