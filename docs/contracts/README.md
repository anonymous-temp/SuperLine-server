# Super-Line contracts (P0)

These documents are the single source of truth shared by every work package. A package may add
internal details, but it may not change anything written here without the commander's approval.
If a contract is wrong or missing something, write the problem in your report and implement the
narrowest reasonable reading; do not silently diverge.

| File | What it fixes | Main producers → consumers |
|---|---|---|
| `00-names.md` | Product vocabulary, banned words, identifiers | everyone |
| `01-architecture.md` | Process, modules, ports, config, file ownership per package, in-process interfaces | everyone |
| `02-events.md` | Event envelope, event kinds, the star-map stream, snapshots | S1, S2, C1–C3 → V1, V2, S4 |
| `03-ledger.md` | Ledger schema, write rules (request ids, natural-key guard), read API | S1, S2 → tools, pages |
| `04-tools.md` + `../../contracts/tools.json` | MCP transport and the tool catalogue (names, params, results) | S1, C1–C3 → app (A1–A3) |
| `05-forecast.md` | Six `/wm/v1/*` endpoints, batched predict stream, placeholder model | S3 → S1 tools, S4, V1, V2 |
| `06-population.md` | 400k patients / 300k doctors model, continence levels, layouts, star-map data API | S2 → V1, V2, C3 |
| `07-integrations.md` | Memory capsule, frontier feed, trial matching adapters and their fakes | C1–C3 → tools, pages, stream |
| `08-app-and-web.md` | App-facing API (inbox, cards, confirm tokens, model proxy, cloud errands), web routes and pages | S1, S4 → A1–A3, V1, V2 |
| `09-round3.md` | Round 3: bootstrap v2 (medical layer, voice, real clock), cards from tool results, snapshot, trial card v2, uploads, memory writes, frontier; overrides older files where they differ | everyone |

Runnable examples: `contracts/schemas/*.schema.json` and `contracts/fixtures/*.json`;
`python -m pytest tests/test_contracts.py` validates every fixture against its schema and the tool
catalogue's own rules. Every package's acceptance includes keeping that test green.

Language rule: code, comments, identifiers, commit messages and these contracts are English.
User-visible strings (what the patient or the audience reads) are Chinese and must follow `00-names.md`.
