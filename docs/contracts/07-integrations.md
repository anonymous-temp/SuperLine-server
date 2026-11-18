# 07 · Integrations: memory capsule, frontier feed, trial matching

The three capabilities already run on the production platform. The server only adapts them; it
never re-implements them. Each has a **platform adapter** (real HTTP) and a **fake adapter**
(in-memory, deterministic) with the same interface, selected per capability by env:
`SUPERLINE_MEMORY=platform|fake`, `SUPERLINE_FRONTIER=platform|fake`, `SUPERLINE_MATCHING=platform|fake`.
Tests use the fakes; the lab uses `platform` once the credentials exist.

When the platform is unreachable or answers an error: the tool returns `ok: false`,
`error.code = "unavailable"`, message "现在取不到……", and everything else keeps working. Never
invent content, never fall back to the fake in production mode.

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
    async def result(self, job_id: str) -> dict                       # {status: queued|running|done|failed, verdict?: eligible|ineligible|uncertain, criteria?: [{text, kind: inclusion|exclusion, verdict: met|not_met|uncertain, evidence, needs?}], finished_at?}
```

Subject for the memory capsule = the patient id (`P000043`), sent as the platform's per-subject
identity. The app never talks to the platform.

## C1 · Memory capsule

| When | What the server does |
|---|---|
| Conversation opening | `mem_open` → `open_context(P000043)` |
| "记住……" | `mem_remember` → `remember` → event `xiaoyin.memory_add` |
| After every turn | the app posts the turn to `POST /app/v1/turns` (A2); the server keeps only the patient's own words, his confirmations and corrections, and forwards them with `submit_turn` |
| "你记得我什么" | `mem_list` |
| "忘掉……" | `mem_forget` → `forget` → event `xiaoyin.memory_forget`; restore from 我的记忆 |

Facts (labs, drugs, scales, check-ins) are not sent to memory; they go to the ledger. C1 adds a
filter that drops lines that look like ledger facts (numbers with units, drug doses) and reports them.

Pages and star map: `GET /api/v1/patients/{id}/memory` (operator) and `GET /m/api/memory` (patient)
return the `list` result plus per-line provenance; the orbit view uses the categories.

## C2 · Frontier feed

- A poller (every 30 simulated minutes, at most every 5 wall minutes) reads recent items with the
  dedicated platform account and stores them in `frontier_items`.
- Relevance per patient: a deterministic score from his disease, drugs (generic + brand), stage,
  treatment phase and topics of interest (from memory: 关心的话题) — keyword and synonym tables in
  `superline/integrations/frontier_terms.json` — then an LLM check for the top candidates only
  ("does this item concern a patient with …? yes/no + why"), cached per item.
- Plain-language rewrite (LLM, DeepSeek through the server's key, cached per item): exactly three
  sentences in plain Chinese, no advice, with the source link in the card’s `source.url`; the card adds "这不是治疗建议".
- Push pacing: ≤ 2 per patient per day, only when no task is running for him, never between 22:00
  and 07:30; feedback `less` halves the daily cap for 14 days, `not_this_kind` blocks that topic.
- Population: relevance is also computed in aggregate (how many of the 400k a new item concerns, by
  disease/drug/stage counts); a `frontier.publish` event carries `relevant` and `pushed`.

The live relevance profile uses active ledger records. MCP calls in progress, unexpired held
proposals and queued or running matching jobs mark a patient busy. Delivery checks activity again
after the model calls. The news card, inbox message and push metadata commit together.
For aggregate relevance C2 maps article terms to structured disease, regimen, ADT, stage and
surgery criteria. `population.count_relevant(criteria)` counts definite prescreen matches.
The event records `relevant_basis: "population"`.

## C3 · Trial matching

- Two tiers: (1) prescreen over the full population and for 周叔 with structured criteria
  (`population.prescreen`, < 5 s per trial); (2) per-criterion match on the platform for one
  consenting patient (minutes), started by `trial_match_start` with a confirm token.
- Trial list: 10–20 real prostate-cancer trials (from the platform's trial search or a public
  registry export, stored in `data/trials.json` with registry id, title, phase, sites, and the
  structured criteria C3 derives; the derivation is checked by hand on 5 trials) plus synthetic
  `SLT-` trials only if fewer than 10 real ones fit.
- Patient summary sent to the platform: generated from the ledger (diagnosis, stage, surgery date,
  regimen, PSA trend, ECOG, comorbidities, continence), no name, ≤ 2,000 characters.
- Result returned to the patient: met / not met / uncertain with what extra test would settle each
  uncertain criterion, and the sentence "最终能否参加由研究医生判断".
- Events: `trial.prescreen` per run (aggregate), `trial.match_result` when a match finishes.
