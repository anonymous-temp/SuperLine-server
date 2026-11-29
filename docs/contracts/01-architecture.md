# 01 · Architecture, modules, ownership

## Runtime shape

One Python process (`python -m superline serve`), asyncio, served by uvicorn with one worker, on the
lab host next to the Android container. Everything heavy is numpy in memory; durable state is one
SQLite file (WAL mode). No other services.

| Item | Value |
|---|---|
| Python | ≥ 3.12 (lab: 3.13) |
| Dependencies (pinned in `pyproject.toml`) | starlette, uvicorn, numpy, httpx; dev: pytest, jsonschema |
| Front end | plain ES modules, no build step; third-party files vendored under `web/vendor/` (three.js copied from `OpenScience/node_modules/.pnpm/three@0.180.0`) |
| Listen | `SUPERLINE_BIND` (default `0.0.0.0`) : `SUPERLINE_PORT` (default `8791`) |
| Base URL the phone uses | `SUPERLINE_PUBLIC_BASE` (default `http://172.17.0.1:8791`, the docker bridge) |
| Data dir | `SUPERLINE_HOME` (default `./var`): `superline.db`, `population.npz`, logs |
| Secrets dir | `SUPERLINE_SECRETS_DIR` (lab: `/root/superline/secrets`, mode 0700). Never inside the repo, never logged, never sent to the app |

## Auth (all simple, all server-side)

| Surface | Credential | Notes |
|---|---|---|
| MCP `/mcp` and app API `/app/v1/*` | `Authorization: Bearer <device token>` | `secrets/devices.json` maps token → patient id. Real users get ids outside the simulated cohort (e.g. `P400001`); nothing assumes which id is a demo. |
| Model proxy `/v1/*` | same device token | see `08-app-and-web.md` |
| Patient pages `/m/*` | `?t=<page token>` once, then cookie `sl_page` | page token = HMAC(device token, patient, expiry 12 h); minted by `GET /app/v1/page-link` |
| Line 星图 `/line/`, admin `/admin/*`, operator APIs `/api/v1/*`, `/wm/v1/*` and star-map assets `/static/vendor/*` | `?k=<operator token>` once, then cookie `sl_op` | operator token in `secrets/operator.token` |
| Hospital `/hospital/*` | none for browsing; booking needs 就诊卡号 + 姓名 on the site | final submission additionally needs a confirm token (see `04-tools.md`) |
| `/healthz` | none | returns `ok`, `server_time` and `today` |
| `/api/v1/health` | operator | adds the simulation rate, storage and backup status, and `memory`, `frontier` and `matching` modes |

## Python package layout and ownership

Each work package edits only the paths it owns. Shared files written in P0 may be changed only
through the commander. Cross-package needs go through the interfaces below.

| Path | Owner | Contents |
|---|---|---|
| `superline/config.py`, `clock.py`, `bus.py`, `db.py`, `db_schema.sql`, `app.py`, `__main__.py`, `ids.py`, `points.py`, `auth.py` | P0 (commander) | shared kernel — see interfaces below; `auth.py` = device/operator/page-token checks, every package uses it |
| `superline/ledger/` | S1 | ledger store and read API |
| `superline/tools/` | S1 (transport + ledger/care/schedule/knowledge groups); C1 `memory.py`; C2 `news.py`; C3 `trials.py` | MCP server and handlers |
| `superline/hospital/` | S1 | 临江医院 site |
| `superline/appapi/` | S1 (A3 adds fields only through the commander) | `/app/v1/*`: inbox, cards, confirm, page links |
| `superline/pages/` | S4 | `/m/*` page routes and `/m/api/*` page data (uses ledger, wm, integrations in-process) |
| `superline/proxy/` | S1 | `/v1/*` model proxy to DeepSeek |
| `superline/population/` | S2 | generation, engine, portrait counters, layouts, stream, prescreen kernel |
| `superline/wm/` | S3 | six `/wm/v1/*` endpoints + placeholder model |
| `superline/integrations/` | C1 `memory.py`, C2 `frontier.py`, C3 `matching.py`; shared `base.py` P0 | adapters (platform + fake) |
| `web/hospital/` | S1 | site assets |
| `web/m/` | S4 | 我的轨迹 / 我的记忆 / 给你看看 |
| `web/line/` | V1 (2D panels, 2D mode), V2 (3D) | Line 星图 |
| `web/vendor/` | commander | vendored libraries |
| `tests/` | each package adds `tests/<package>_*.py`; `tests/test_contracts.py`, `tests/test_names.py` are P0 |
| `scripts/` | T2 regression scripts; lab helpers by the commander |

## Shared kernel interfaces (P0 code, importable by everyone)

```python
# superline/clock.py — the only source of "now"
clock.now() -> datetime            # simulated, tz +08:00
clock.today() -> date
clock.rate() -> float              # sim seconds per wall second (1, 30, 300)
clock.set_rate(rate: float)
await clock.advance(days: float)   # time machine: jumps sim time; listeners run the skipped span
clock.on_advance(callback, *, key=None) -> unsubscribe  # same key replaces the earlier listener
clock.on_rate(callback)            # callback(rate)
clock.save(conn) / clock.restore(conn, default_start)
clock.iso(dt=None) -> str          # ISO with +08:00

# superline/bus.py — in-process pub/sub of events (02-events.md envelope)
bus.reserve_id() -> int            # reserve before commit and publish with this id afterwards
bus.publish(event: dict) -> dict   # assigns id, sim_time, wall_ms if missing; returns the stored event
bus.subscribe(fn) -> unsubscribe   # fn(event) called synchronously, must be cheap
bus.recent(n) -> list[dict]

# superline/db.py
db.connect() -> sqlite3.Connection # one per thread; WAL; schema from db_schema.sql applied once
db.tx() -> context manager         # BEGIN IMMEDIATE … COMMIT

# superline/points.py — the 154 portrait points + extension points
points.ALL: dict[str, Point]       # key "point_629" / "x_pads" → Point(key, name, kind, options, multiple, unit, group)
points.continence_level(pads: int|None, leak_g: float|None) -> int|None   # 00-names.md rule

# superline/ids.py
ids.patient(n: int) -> "P000043";  ids.patient_num("P000043") -> 43;  ids.doctor(n) ; ids.new_proposal() ; ids.new_card()
```

Interfaces each package must expose for the others (stubs exist from P0; the owner replaces them):

```python
# superline/ledger/__init__.py  (S1)
add_fact(patient, point, value, observed_at, source_kind, source_ref=None, request_id=None) -> dict  # 03-ledger.md
facts(patient, point=None, since=None, until=None, status="active") -> list[dict]
timeline(patient, since=None, until=None) -> list[dict]

# superline/population/__init__.py  (S2)
state_of(patient) -> dict          # current point values + continence level + hidden vars (for wm)
apply_external(event)             # True when the live projection owns delivery, otherwise the caller publishes
mark_live(patient) -> None
prescreen(criteria: dict) -> dict  # 07-integrations.md, C3 calls it; must run < 5 s on 400k
snapshot() -> dict                 # 02-events.md snapshot payload
routes() -> list[starlette.routing.BaseRoute]

# superline/wm/__init__.py  (S3)
state(req) / predict(req) (sync; returns full result) / predict_stream(req) (async iterator of batches)
baseline(req) / peers(req) / impact(req) / attribution(req)
routes()

# superline/integrations/base.py  (P0) — adapter protocols, see 07-integrations.md
```

`superline/app.py` (P0) builds the Starlette app by concatenating each package's `routes()` and
starts background tasks registered via `superline.app.register_startup(coro_fn)`.

## Process lifecycle

1. Load config, open DB, load or generate the population (`population.npz` cached; regenerated if
   missing or if the generator version changed), restore the clock from DB (`meta` table).
2. Start the event engine (S2) and the stream aggregator (S2), the inbox scheduler (S1), adapters' pollers (C2).
3. Serve. On SIGTERM: stop engines, flush DB, persist clock.

Restart must not lose ledger rows, bookings, proposals, inbox messages, the clock, or the event id
high-water mark. The population itself may be regenerated deterministically (fixed seed) but the
state changes applied since generation must be replayed from the persisted event log of state
transitions (`transitions` table, see `06-population.md`).

Transactions that change durable state checkpoint simulated time and the allocated event ID
high-water mark in SQLite before commit. The periodic checkpoint also covers idle periods.

## Logging

JSON lines to `var/logs/superline.log`; one line per HTTP request (method, path, status, ms), per
tool call (tool, patient, ms, ok, request_id), per model-proxy call (model, prompt/completion tokens,
ms). Never log secrets, tokens, or full model prompts.
