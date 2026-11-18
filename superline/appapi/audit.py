"""Write structured service audit records without including HTTP bodies."""
import json
import logging
import time

from starlette.exceptions import HTTPException
from starlette.routing import Route

from ..config import CONFIG

log = logging.getLogger(__name__)


def record(kind, **fields):
    target = CONFIG.home / "logs" / "superline.log"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"kind": kind, **fields}, ensure_ascii=False) + "\n")
    except OSError:
        log.exception("audit log is unavailable")


class AuditRoute(Route):
    """Log elapsed time through the final ASGI body message, including streamed calls."""

    async def handle(self, scope, receive, send):
        began = time.monotonic()
        status = 500

        async def observed(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await super().handle(scope, receive, observed)
        except HTTPException as exc:
            status = exc.status_code
            raise
        finally:
            record("http_request", method=scope["method"], path=self.path, status=status,
                   ms=round((time.monotonic() - began) * 1000, 2))
