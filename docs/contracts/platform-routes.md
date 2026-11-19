# Platform routes and decisions for C1–C3

Facts with file:line evidence: `docs/reference/platform-integration.md` (read from the platform code at
github/main 02e375484). This file records what we decided on top of those facts. Production base:
`https://82.156.128.153` (valid TLS, no pinning needed).

## Credentials (lab `SUPERLINE_SECRETS_DIR`; dev box copies under `.evimed-local/secrets/superline-*`)

| File | What |
|---|---|
| `memory.key` | organization memory key `evk_…` of account `superline-svc` (key id `agk_vHO8SK8c__XV`, `subjects: true`, scopes memory.read / history.read / write / remember / manage, expires 2027-11-18). Production lists `superline-svc` in `OPEN_SCIENCE_AGENT_MEMORY_API_INTERNAL_USERS`. |
| `platform-account.json` | `{"base","username":"superline-svc","password"}` — dedicated platform account; `/api/me` features frontier ✓, vcr ✓ |

Never print either. Errors from the platform look like `{"error": "…", "code": "…", "requestId": "…"}`;
branch on `code`. Send `X-Request-Id` on every call and log the returned `X-Open-Science-Request-Id`.
Shared rate limits: 600 requests/min per egress IP on `/api/*`; memory 120/min per key; login 20 per 5 min
per IP (log in once, keep the 7-day session, re-login on 401).

## C1 memory (`/api/agent-memory/v1`, `Authorization: Bearer <memory.key>`)

- **Always send `X-Subject: <patient id>`** (e.g. `P000043`). A call without it reads/writes the service
  account's own memory — the adapter must refuse to send any request without a subject.
- First contact for a subject: `PUT /settings {"learningPaused": false}` (idempotent; creates the subject).
  `P000043` already exists.
- `mem_remember` → `POST /remember {"statement", "source": {"client": "superline", "sessionId", "messageId", "saidAt"}}`.
  Asynchronous (~12 s). Same `(client, sessionId, messageId)` is idempotent. Keep our own table
  `memory_sources(patient, message_id, session_id, text, said_at)` so 我的记忆 can show the day and the
  original sentence (the platform keeps no quotation).
- After each turn (`POST /app/v1/turns`) → `POST /episodes {"sessionId", "messages": [...]}` then
  `POST /notes/{candidateId}/confirm {"expectedRevision"}` (only the patient's own words are extracted).
- `mem_list` / 我的记忆 → `GET /records?pageSize=200` (+ `GET /dashboard` for recent changes). Category
  mapping: `profile` → 关于我 (`about`); `preference`, `correction`, `behavior` → 我的习惯 (`habit`);
  `follow_up`, `decision`, `project_fact` → 我在办的事 (`doing`); anything else → `about`.
  Link lines to sentences through `evidence[].externalSource.messageId`.
- `mem_recall` → `POST /recall {"query", "limit"}`; `mem_open` → `GET /context` (404 = new subject → empty context).
- `mem_forget` → by line: `POST /records/{id}/forget {"expectedVersion"}`; by sentence: `POST /forget {"statement"}`
  (enabled in production). Restore: `GET /forgotten` then `POST /records/{id}/restore {"expectedVersion"}`.
- Note: the platform files the patient's own health statements under `profile`. We do not send ledger
  facts with `/remember`, but extraction may still keep some; show them as they are.

## C2 frontier (`/api/frontier/*`, logged-in session of `superline-svc`)

- Login: `POST /api/auth/login {username, password}` → cookie `os_session` + `data.csrfToken`; no `Origin` header.
- Pull: `GET /api/frontier/items?view=all&tag=prostatic-neoplasms&window=7d`, same with
  `tag=urinary-incontinence`, `specialty=urology`, plus keyword passes `q=盆底`, `q=雄激素剥夺`, `q=前列腺癌术后`
  (`sort=relevance`); detail `GET /api/frontier/items/{id}` for `abstract`/`body`. Dedupe, then our own
  relevance and rewrite (07-integrations.md). Reading costs no platform model call.
- Use only the service account (reading marks it as an active reader).

## C3 matching

- Prescreen is ours (population + `data/trials.ctgov.json` eligibility text → structured criteria).
- Per-criterion match = a platform conversation (≈ 3–5 min measured 2026-11-19, ≈ CNY 2–3 per run, one runtime slot; the
  estimate shown to the patient is the median of the last 5 successful checks, clamped 3–30 min, default 5):
  login → `POST /api/projects {name}` (one project per job `superline-match-<job>` while `SUPERLINE_MATCH_PROJECT_PER_JOB=1`,
  the default: the platform refused model calls in a project holding ≥ 2 matching studies — `vcr_cloud_processing_not_authorized`,
  fix on platform branch `superline/vcr-egress-cross-study`; after the job: stop its runtime, then
  `DELETE /api/projects/<id> {"confirm": "<id>"}`; with the switch off, reuse one project `superline-matching`) → `POST /api/runtime/sessions`
  (header `X-Open-Science-Project`) → `PUT /api/research-sessions/{sid} {"mode": "open-domain"}` → poll
  `GET /api/patient-matching?projectId=` until `state == "effective"` (install if needed) →
  `POST /api/agent-runs/dispatch {sessionId, dispatchId, text, line: "answer"}` (not `automated`; text =
  patient summary + trial id + "只评这个试验；不要提问，把缺失事实列在结果里；最后调用 match_report（json）") →
  follow `GET /api/runs/{runId}/events` (SSE) or poll → read the `match_report` artifact
  (`/api/vcr/studies/{studyId}/matching/native/{taskId}/reports/{resultId}.json`).
- Map `clinicalEligibility` eligible/ineligible/uncertain → our verdicts; per criterion
  `satisfied` → met, `not-satisfied` → not_met, `unknown` → uncertain (with `missingFact` → "needs").
- One match at a time for the service account; queue the rest.
