"""`python -m superline serve` — start the server."""
from __future__ import annotations

import sys


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "serve"
    if cmd == "serve":
        import uvicorn
        from .app import create_app
        from .config import CONFIG
        uvicorn.run(create_app(), host=CONFIG.bind, port=CONFIG.port, log_level="warning", workers=1,
                    timeout_keep_alive=75)
        return 0
    print(f"unknown command {cmd!r}; use: serve", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
