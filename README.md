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

Front end: plain ES modules, no build step. three.js is vendored at `web/vendor/three/`; pages load it
with an import map: `{"imports": {"three": "/static/vendor/three/three.module.min.js"}}`.

`legacy/` holds the slim single-file service from the first recorded walk-through and its lab
drivers — reference only, not imported.
