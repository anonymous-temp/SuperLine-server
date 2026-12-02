# Super-Line server

Backend for the Super-Line Android app (assistant 小茵) and the Line 星图 back-office screen:
ledger, MCP tools, 400k/300k population and event engine, forecast interface, integrations with the
platform's memory capsule / frontier feed / trial matching, 临江医院 site, patient pages.

Start here: `docs/contracts/README.md`.

```bash
uv venv .venv --python 3.12 && uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/python -m pytest -q          # contracts, names, kernel and package tests
.venv/bin/python -m superline serve    # http://0.0.0.0:8791
```

Run all server tests in one pytest invocation and all JavaScript tests in one Node runner invocation.

```bash
PYTHONPATH="$PWD" nice .venv/bin/python -m pytest -q
nice node --test --test-isolation=none tests/*.mjs web/line/tests/*.test.mjs web/line/space/tests/*.test.mjs
```

Front end: plain ES modules, no build step. three.js is vendored at `web/vendor/three/`; pages load it
with an import map: `{"imports": {"three": "/static/vendor/three/three.module.min.js"}}`.

`legacy/` holds the slim single-file service from the first recorded walk-through and its lab
drivers — reference only, not imported.

## Offline integration check

Run `.venv/bin/python scripts/int_smoke.py` from the checkout after installing the dev dependencies.
The script starts one temporary loopback HTTP listener with the full application lifespan, 20,000
patients, the simulation engine, three fake adapters and a scripted model transport for news
rewriting. It creates its own temporary database and test credentials inside the checkout and
removes them on exit. Each step prints its result and elapsed time. A failure exits nonzero.

## Server environment

| Variable | Default | Purpose |
|---|---|---|
| `SUPERLINE_MEMORY`, `SUPERLINE_FRONTIER`, `SUPERLINE_MATCHING` | `fake` each | Independently select `platform` or `fake` for memory, frontier items and trial matching. |
| `SUPERLINE_HOME` | `./var` in the checkout | Database, population cache, uploads and service logs. |
| `SUPERLINE_SECRETS_DIR` | `./var/secrets` in the checkout | Location of device and operator credentials and platform configuration. |
| `SUPERLINE_BIND`, `SUPERLINE_PORT` | `0.0.0.0`, `8791` | Listen address and port. |
| `SUPERLINE_PUBLIC_BASE` | `http://172.17.0.1:8791` | Base URL included in bootstrap and page links. |
| `SUPERLINE_POP_N`, `SUPERLINE_DOC_N`, `SUPERLINE_DETAIL_N` | `400000`, `300000`, `20000` | Patient, doctor and detail sample sizes. |
| `SUPERLINE_POP_SNAPSHOT`, `SUPERLINE_POP_SNAPSHOT_HOURS` | `1`, `6` | Start from `var/population-state.npz` and replay only later transitions; periodic write interval (see `ops/README.md`). |
| `SUPERLINE_ENGINE`, `SUPERLINE_SEED` | `1`, `20261118` | Enable simulation with `1` or disable with `0`. Seed controls generation and simulation. |
| `SUPERLINE_START` | `2026-11-18T08:00:00+08:00` | Simulated time on first start. Subsequent starts restore the saved clock. |
| `SUPERLINE_WM_DELAY_MS`, `SUPERLINE_FAKE_MATCH_DELAY` | `0`, `0.2` | Forecast stream batch delay in milliseconds and fake match delay in seconds. |

The model proxy and the frontier relevance/rewrite model use DeepSeek credentials independently
of the item feed mode. The offline check supplies the model transport locally. Platform adapter
credential formats are documented in `docs/contracts/platform-routes.md`.
