# 05 · Forecast and the world-model interface

The six forecast endpoints use the model and clinical inputs described by the selected disease spec.
A public account selects the spec through `condition_record`. Its forecast uses the account's own
dated ledger observations and, for time on treatment, the recorded regimen start date. Operator
profiles written before this tool was added retain their prior behavior.

All endpoints: `POST /wm/v1/<name>`, JSON in/out, operator auth or an internal call through
`superline.wm`. Every response carries `model: {"name": "placeholder", "version": "…", "estimate": true}`
and `server_time`.

| Endpoint | Request | Response |
|---|---|---|
| `state` | `{patient, as_of?}` | `{patient, as_of, level, level_probs: [5], k_recovery: {mean, lo, hi}, adherence: {mean, lo, hi}, drivers: [{point, value, observed_at}]}` |
| `predict` | `{patient, weeks: 4–52, n: 1–2000 (default 1000), scenario: {pfmt_sets_per_day?: 0–6} \| null, seed?, stream?: bool}` | see below |
| `baseline` | `{patient, point}` | `{point, median, p25, p75, n, window_days, last: {value, observed_at}, delta_vs_median}` |
| `peers` | `{patient, k?: 200}` | `{k, match_on: [..], peers: [{patient, similarity, weeks_since_surgery, level_path: [..]}] (≤ 50 returned), position: {percentile, of_point}}` |
| `impact` | `{patient, fact: {point, value, observed_at}}` | `{changed: [{what, before, after}], forecast_shift: {weeks_to_goal_median: [before, after]}}` |
| `attribution` | `{patient, before_ts, after_ts}` | `{delta: {weeks_to_goal_median}, contributions: [{fact_id, point, share}]}` |

The course map (`superline.course_map`, docs/design/course-map.md) reads `predict` once per request (1,000 paths to the
largest of the spec's `course.horizons_weeks`, plus one run per `compare_fork`) and `p_by_week` at each horizon; it never
builds the population.

## `predict` result

Non-streaming (`stream: false`, used by tools):

```json
{
  "patient": "P000043", "weeks": 16, "n": 1000, "scenario": {"pfmt_sets_per_day": 3},
  "start": {"week": 12, "level": 2, "pads": 2.1},
  "quantiles": {"weeks": [12, 13, …], "p10": […], "p25": […], "p50": […], "p75": […], "p90": […]},
  "goal": {"definition": "连续 7 天每天不超过 1 片垫", "p_by_week": […], "weeks_to_goal": {"median": 9, "p25": 6, "p75": 14, "never_within_horizon": 0.08}},
  "paths_sample": [[2.1, 2.0, …], …],
  "model": {"name": "placeholder", "version": "0.1", "estimate": true}
}
```

`paths_sample` has at most 50 paths in the non-streaming form.

Streaming (`stream: true`, used by pages and the star map): `application/x-ndjson`, one JSON per line:

1. `{"type": "meta", "patient", "weeks", "n", "scenario", "start", "model"}`
2. `{"type": "paths", "from": 0, "paths": [[…weekly pads…], …]}` — first batch of 40 paths, then
   batches until `n` paths have been sent (batch size ≤ 200). Path values are expected pads/day
   per week (float, 1 decimal); a path may end early (`null`) when the goal is reached and held.
3. `{"type": "summary", "quantiles": …, "goal": …}`
4. `{"type": "end"}`

Pages must draw whatever has arrived; a slow model only delays later batches. S3 ships a
`SUPERLINE_WM_DELAY_MS` setting (per-batch artificial delay) so V2/S4 can prove they draw batches as
they come.

## Continence recovery model

- **Individual**: weekly expected pads `p(t+1) = p(t) · exp(−k_eff) + noise`, where
  `k_eff = k_recovery · (0.6 + 0.15 · pfmt_sets_per_day)` and `k_recovery` comes from the hidden
  variable of the population (or from the patient's ledger: recent pad trend, training adherence,
  weeks since surgery, age). Noise: log-normal, σ = 0.18 per week, plus a 5 % weekly chance of a
  setback (+30 %). Floor 0. The parameters and their provenance are in the disease spec.
- **Population**: a 5×5 weekly transition matrix between continence levels, modulated by each
  patient's `k_recovery` and adherence (06-population.md). The engine uses it to move people.
- Deterministic for a given `(patient, ledger version, scenario, seed)`.
- Latency target: 1,000 paths × 52 weeks < 30 ms.

## What makes it visibly model-driven (V2, S4 must honour)

The forecast starts at the patient's current state point; paths grow week by week; different
scenarios fork from the same point; a new fact moves the state point first, the old bundle fades,
the new one grows; the time machine moves everyone by the transition model.
