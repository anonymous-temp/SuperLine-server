# 病程路线图（course map）

Owner, 2026-12-02: 「推演基本上就是没用的，走的是每个指标的变化推演」 → replace the indicator forecast with a course map.
Accepted design (owner: 「路线图设计稿都按你推荐的来」). This file is the contract; tests hold the code to it.

## What it answers

Three questions, in this order: what is likely to happen next, roughly when, and what to do now.

## Shape

One route, left to right in time:

1. **Stations behind** — what has happened, from the person's own record.
2. **Now** — where the person stands today.
3. **Next station** — the next planned check and the signals that should bring it forward.
4. **Branches** — what happens if the course changes (for a cancer on targeted therapy: progression), and what the options are then.

Each station can be acted on from where it is shown: book the check, set a reminder, check a trial, get questions to ask the doctor.

The indicator curves are not deleted: they move inside the station they belong to (the marker's curve in “now”, a panel's values in its past station).

## Rules

- **Every number comes from code**: the ledger (recorded facts) or the forecast engine (`superline.wm`). No model computes, rounds or estimates a number for the map. The chat model may explain the map in plain words; it reads numbers from the tool result.
- **Medical content is data, not code.** Follow-up intervals, early-warning rules, branch steps and the questions to ask are fields in `data/diseases/<id>.json` under `course`, each with a `source` id that resolves in that file's `sources`. A field that cannot be sourced is left out; it is never invented.
- Guideline options in a branch come from the live evidence lookup (`tools.knowledge.guideline`) with their citation, cached per disease and query for 7 days; trial options come from the live trial prescreen (`trial_prescreen`). When a lookup is unavailable, the branch says what is missing and shows the rest.
- **No regex over language.** Plain-language page text is built from data fields and fixed templates over those fields.
- Probabilities are stated with what they are conditional on (「按你现在的情况和记录，从今天算起」) and labelled as estimates of the reference model, not promises. No page-wide disclaimer.

## Data

`data/diseases/<id>.json` gains a `course` block, for example (lung, EGFR, first-line osimertinib):

```json
"course": {
  "horizons_weeks": [12, 26, 52],
  "follow_up": [
    {"id": "imaging", "zh": "胸部 CT", "every_weeks_from_action": "follow_up_weeks", "anchor_points": ["x_ct"], "source": "..."},
    {"id": "markers", "zh": "肿瘤标志物", "every_weeks": 4, "anchor_points": ["x_cea", "x_cyfra211"], "source": "..."}
  ],
  "early_signals": [
    {"id": "marker_rise", "kind": "marker_threshold", "point": "x_cea", "rule": "current_state", "zh": "CEA 升到 {threshold} {unit} 以上", "source": "cea_rise"},
    {"id": "symptom", "kind": "symptom", "red_flag": "breathing_chest_or_consciousness", "source": "..."}
  ],
  "branches": [
    {"id": "progression", "when_state": "progression", "zh": "如果出现进展",
     "checks": [{"zh": "...", "source": "..."}],
     "guideline_queries": ["奥希替尼 耐药 后续治疗"],
     "trials": true,
     "ask_doctor": [{"zh": "...", "source": "..."}]}
  ]
}
```

`marker_threshold` with `rule: current_state` uses the model's own parameters (`model.current_state.rise_from_nadir`,
`progression_ratio_upper_normal`, `outcome.upper_normal`) and the person's nadir from the ledger, so the threshold is the
person's, computed in code: `max(upper_normal, nadir × (1 + rise_from_nadir))`, and stated with the nadir it came from.

## API

- `GET /m/api/course-map` (page token like the other `/m/api/*`): the whole map.
- MCP tool `course_map` (read-only, no arguments): the same document, compact, for the chat.

```json
{
  "disease": {"id": "nsclc_egfr_tki", "zh": "肺癌 · EGFR 靶向治疗"} | null,
  "as_of": "2026-12-02",
  "behind": [{"date": "...", "kind": "diagnosis|treatment|panel|visit|event", "title": "...", "values": [...], "source": "ledger"}],
  "now": {
    "weeks_on": 104, "state_share": {"response": 0.55, "stable": 0.35, "progression": 0.10},
    "marker": {"point": "x_cea", "latest": {...}, "nadir": {...}, "baseline": {...}, "curve": "quantiles from the engine"},
    "goal": [{"weeks": 12, "still": 0.93}, {"weeks": 26, "still": 0.81}, {"weeks": 52, "still": 0.62}],
    "conditional_on": "...", "model": {"id": "...", "version": "...", "sources": [...]}
  },
  "next": [{"id": "imaging", "zh": "胸部 CT", "due": "2026-12-20", "basis": "last 2026-10-25 + 8 weeks", "booked": null,
            "actions": [...]}],
  "early_signals": [{"id": "marker_rise", "text": "CEA 升到 10.4 ng/mL 以上就提前去", "threshold": 10.4, "nadir": {...}}],
  "branches": [{"id": "progression", "probability_by_horizon": [...], "checks": [...], "guidelines": [...],
                "trials": {"recruiting": 3, "top": [...]}, "ask_doctor": [...], "missing": [...]}],
  "missing": ["没有记录开始用药的日期，「已经用药多少周」无法计算。"]
}
```

`actions` are the existing ways to act: a chat prompt the page sends into the conversation (as the memory page does), a
reminder through the existing reminder path, a trial check through `trial_prescreen`. No new booking path.

## Without a disease model

An account with no recorded condition still gets a map: stations behind from its ledger (panels, visits), the next
station from its booked appointments and reminders, and no forecast. Phase 2 (after this one ships): recognised risk
calculators on checkup data (for example China-PAR ten-year cardiovascular risk) and the national screening schedule, as
data with sources, in the same `course` shape.

## Page

`/m/trajectory` opens on the map (top), with the existing record views below it. Stations are a vertical route on a
phone (past at the top, now in the middle, next and branches below). A station opens in place to its details. No
explanatory text on the page beyond the station contents.

## Acceptance

Three accounts — lung on osimertinib (seeded demo data on a throwaway account), prostate after surgery, and one with no
condition — each walked through the API and the page; every number on the map checked against the ledger or a direct
engine call; tests pin the data rules (every `course` field has a resolvable source; thresholds equal the formula; the
goal probabilities equal the engine's).
