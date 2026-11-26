# 00 · Names and identifiers

## Product vocabulary (user-visible, exact spelling)

| Thing | Chinese (shown) | Code identifier |
|---|---|---|
| Android app | Super-Line | `superline` (package `com.superline.app`) |
| The assistant inside the app | 小茵 | `xiaoyin` |
| Backend | Super-Line 服务端 (docs may say 服务端) | `superline` (Python package) |
| Back-office big screen | Line 星图 | `line` (route `/line/`) |
| Patient page: own data | 我的轨迹 | `trajectory` (route `/m/trajectory`) |
| Patient page: what the assistant remembers | 我的记忆 | `memory` (route `/m/memory`) |
| Patient page: pushed news and trials | 给你看看 | `foryou` (route `/m/foryou`) |
| Hospital website | 临江医院 | `hospital` (route `/hospital/`) |
| Demo patients | data only: `data/seed/patients/*.json`, seeded onto any id by the operator | — |

## Banned words

Nothing user-visible, no identifier, file name, route, tool name, log line or comment may contain:
`岛`, `明日岛`, `小满`, `演示`, `island`, `mingri`, `demo` (as a product word; `demo` may appear only
inside third-party code we did not write). Use the table above instead. The hospital is simply
临江医院, never a "demo hospital". Generated text (event sentences, page copy) follows the same rule.
`tests/test_names.py` greps the repository (excluding `.git`, `node_modules`, vendored third-party
files under `web/vendor/`) and must stay green.

## Identifiers

| Kind | Format | Example | Notes |
|---|---|---|---|
| Patient | `P` + 6 digits, `P000001`–`P400000` | `P000043` | The original 100-person cohort `P001`–`P100` maps to `P000001`–`P000100` (same number). 周叔 = cohort `P043` = `P000043`. |
| Doctor | `D` + 6 digits, `D000001`–`D300000` | `D012345` | |
| Trial | registry id as published, else `SLT-` + 4 digits | `NCT05123456`, `ChiCTR2400081234`, `SLT-0007` | Synthetic trials use `SLT-`. |
| Frontier item | platform item id prefixed `fr:` | `fr:9b1f…` | |
| Memory line | platform line id prefixed `mem:` | `mem:…` | |
| Event | integer, strictly increasing per server process lifetime, persisted high-water mark | `918273` | |
| Ledger fact | integer row id | `5531` | |
| Request id (writes) | client-chosen string, 8–80 chars `[A-Za-z0-9_.:-]` | `ck-2026-11-18-01` | idempotency key |
| Booking proposal | `prop_` + 12 hex | `prop_3fa2c19b0d1e` | |
| Confirm token | `cfm_` + 32 urlsafe chars | | one-time, never shown to the model |
| Card | `card_` + 12 hex | `card_a1b2c3d4e5f6` | rendered by the app / pages |

Anonymous display id (star map, panels): the patient id itself. How a person is addressed (his
profile `address_as`, from a seed file or from what he told 小茵) is shown only on his own phone.

## Dates and times

- The server owns "now". All times are ISO-8601 with offset `+08:00` (Asia/Shanghai); dates are
  `YYYY-MM-DD`. Simulated time and wall time are different fields (`sim_time`, `wall_ms`).
- The clock starts at `SUPERLINE_START` (default `2026-11-18T08:00:00+08:00`).
- Every tool result and every API response that carries data includes `server_time` (simulated, ISO)
  and `today` (simulated date).

## Continence levels (used everywhere)

| Level | Code | Chinese | Rule (from the latest of: pad count per 24 h, 1-h pad-test leak grams) |
|---|---|---|---|
| 0 | `dry` | 干爽 | 0 pads and leak < 2 g |
| 1 | `nearly` | 基本干爽 | ≤ 1 safety pad, or leak 2–10 g |
| 2 | `mild` | 轻度漏尿 | 2 pads, or leak 10–20 g |
| 3 | `moderate` | 中度漏尿 | 3–4 pads, or leak 20–50 g |
| 4 | `severe` | 重度漏尿 | ≥ 5 pads, or leak > 50 g |

When the two inputs disagree take the worse level. Patients with no continence data are level
`null` and drawn in their own grey group ("未评估").

Every number that comes from the placeholder forecast model is labelled 估计 wherever it is shown.
