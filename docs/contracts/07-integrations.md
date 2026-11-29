# 07 · Integrations: memory capsule, frontier feed, trial matching

The three capabilities already run on the production platform. The server only adapts them; it
never re-implements them. Each has a **platform adapter** (real HTTP) and a **fake adapter**
for testing with the same interface, selected per capability by env:
`SUPERLINE_MEMORY=platform|fake`, `SUPERLINE_FRONTIER=platform|fake`, `SUPERLINE_MATCHING=platform|fake`.
Tests select `fake` explicitly, which is also the default for local tests. Production sets all
three variables to `platform`. An unknown mode fails at startup. `GET /api/v1/health` reports the three
selected modes in `integrations` for authenticated operators.

Unreachable platforms, upstream service errors, and malformed success responses are
`Unavailable`. Tools report `error.code = "unavailable"` with a fixed Chinese message. A matching
job that hits such an error ends in `failed` with an unavailable reason. Platform mode never falls
back to the fake.

The concrete platform routes, headers and quirks are in `docs/contracts/platform-routes.md`
(written by the commander from the platform code; C1–C3 read it first).

Credentials (lab `SUPERLINE_SECRETS_DIR`): `memory.key` (organization key that acts for many
subjects), `platform-account.json` (`{"base": "https://…", "username": "…", "password": "…"}`).

## Interfaces (`superline/integrations/base.py`, P0)

```python
class MemoryAdapter(Protocol):
    async def open_context(self, subject: str) -> dict            # {address_as, about[], habits[], doing[], text}
    async def remember(self, subject: str, text: str, category: str | None, source_text: str | None) -> dict  # {line_id, category, text}
    async def recall(self, subject: str, query: str, limit: int = 8) -> list[dict]
    async def forget(self, subject: str, line_id: str | None, text: str | None) -> dict   # {line_id, restorable: True}
    async def restore(self, subject: str, line_id: str) -> dict
    async def list(self, subject: str) -> dict                     # {groups: {about: [...], habit: [...], doing: [...]}} each line {line_id, text, category, created_at, source: {date, text}}
    async def submit_turn(self, subject: str, turn: list[dict]) -> dict   # [{role: user|assistant, text, ts}] → {accepted, job_id?}
    async def overview(self, subject: str) -> dict                 # counts per category, last change

class FrontierAdapter(Protocol):
    async def recent(self, since: datetime | None, limit: int) -> list[dict]   # raw professional items
    async def search(self, query: str, limit: int) -> list[dict]
    # item: {item_id, title, summary, url, source, published_at, topics[], language}

class MatchingAdapter(Protocol):
    async def start(self, patient_summary: str, trial: dict) -> dict  # {job_id, status: "queued"|"running"}
    async def result(self, job_id: str) -> dict                       # {status: queued|running|done|failed, verdict?: eligible|ineligible|uncertain, criteria?: [{text, kind: inclusion|exclusion, verdict: met|not_met|uncertain, effect: pass|blocks|unknown, evidence, needs?}], counts?: {met, not_met, uncertain, pass, blocks, unknown, not_applicable, total}, finished_at?}
```

Subject for the memory capsule = the patient id (e.g. `P400001`), sent as the platform's per-subject
identity. The app never talks to the platform.

## C1 · Memory capsule

| When | What the server does |
|---|---|
| Conversation opening | `mem_open` → local memory mirror first (`as_of`, `syncing`), background `open_context(<patient>)` refresh |
| "记住……" | `mem_remember` → `remember` → event `xiaoyin.memory_add` |
| After every turn | the app posts the turn to `POST /app/v1/turns` (A2); the server keeps only the patient's own words, his confirmations and corrections, and forwards them with `submit_turn` |
| "你记得我什么" | `mem_list` (mirror first, same as 我的记忆: `GET /m/api/memory` answers from the mirror and reports `syncing`/`synced_at`; a reset deletes the platform subject with `DELETE /subject`) |
| "忘掉……" | `mem_forget` → `forget` → event `xiaoyin.memory_forget`; restore from 我的记忆 |
| "把……改成……" | `mem_update` → forget old + remember new (rolled back on failure) → events `xiaoyin.memory_add` |

Facts (labs, drugs, scales, check-ins) go to the ledger. Tools, memory page writes, and turn
forwarding share the ledger-fact filter for numbers with units, drug names and doses, and check-in
counts. The page validates a replacement before forgetting the old line. Remember and forget
publish the same events as the tools. Restore refreshes the memory views.

The platform caller-error allowlist is `agent_memory_payload_invalid`, `memory_content_refused`,
`memory_conflict`, `capsule_not_found`, `note_not_found`, and `memory_not_found` for record
mutations only. They map to `invalid_argument` or `not_found` in Chinese. A context request's
`404 memory_not_found` for an uninitialized subject represents an empty context. Other upstream
errors, including key scope or project denial and paused learning, map to `unavailable`.

In server fake mode `memory_cache` stores active and forgotten memory lines per patient so they
survive restart. Platform mode reads the platform and uses only the short-lived in-process cache
for operator views. `memory_sources` stores provenance for platform submissions.

Pages and star map: `GET /api/v1/patients/{id}/memory` (operator) and `GET /m/api/memory` (patient)
return the `list` result plus per-line provenance; the orbit view uses the categories.

## C2 · Frontier feed

- A poller reads recent items with the dedicated platform account and stores them in `frontier_items`.
- The personal page and push cycle use the same relevance decision. The model judges each candidate
  against the patient's recorded condition and regimen, active clinical observations and recalled
  interests. The decision is cached by item, patient, and context. The personal page asks the
  patient to describe their condition when the account has no context. Explicit public search
  remains available through `news_search` with `scope: "public"`.
- Plain-language rewrite (LLM, DeepSeek through the server's key, cached per item): exactly three
  sentences in plain Chinese, no advice, with the source link in the card’s `source.url`; the card adds "这不是治疗建议".
- Pushes are limited to one per patient per day and wait until the patient has no task running. The quiet
  period starts at 22:00 inclusive and ends at 07:30 exclusive. Feedback `less` halves the daily
  cap for 14 days. `not_this_kind` requires an identifiable topic from a prior push.
- Population: relevance is also computed in aggregate (how many of the 400k a new item concerns, by
  disease/drug/stage counts); a `frontier.publish` event carries `relevant` and `pushed`.

The live relevance profile uses active ledger records. MCP calls in progress, unexpired held
proposals and queued or running matching jobs mark a patient busy. Delivery checks activity again
after the model calls. The news card, inbox message and push metadata commit together.
For aggregate relevance C2 maps article terms to structured disease, regimen, ADT, stage and
surgery criteria. `population.count_relevant(criteria)` counts definite prescreen matches.
The event records `relevant_basis: "population"`. Its `pushed` field counts actual inbox pushes
for that item during the poll that first publishes it, and stays zero if there were none then.

## C3 · Trial matching

- Two tiers: (1) prescreen over the full population and for each patient with structured criteria
  (`population.prescreen`, < 5 s per trial); (2) per-criterion match on the platform for one
  consenting patient (minutes), started by `trial_match_start` with a confirm token.
- Trial list: 10–20 real prostate-cancer trials (from the platform's trial search or a public
  registry export, stored in `data/trials.json` with registry id, title, phase, sites, and the
  structured criteria C3 derives; the derivation is checked by hand on 5 trials) plus synthetic
  `SLT-` trials only if fewer than 10 real ones fit.
- Patient summary sent to the platform: generated from the ledger (diagnosis, stage, surgery date,
  regimen, PSA trend, ECOG, comorbidities, continence), no name, ≤ 2,000 characters.
- Result returned to the patient by **effect on joining** (an exclusion criterion that is *not* met passes): inclusion
  pass → 符合, blocks → 不符合; exclusion pass → 未发现排除情况, blocks → 有排除情况; unknown → 待确认. Counts say
  "9 条里 2 条不符合" (blocks only), ordered blocks → unknown → pass. Each criterion keeps its raw `verdict` too.
- Uncertain criteria say what extra test would settle each
  uncertain criterion, and the sentence "最终能否参加由研究医生判断". When `missingFact` is
  absent, use the corresponding catalogue criterion's `needs_zh` when available. Failed jobs
  expose fixed Chinese reasons selected by error code. The original error text goes to logs.
- Events: `trial.prescreen` per run (aggregate), `trial.match_result` when a match finishes.
