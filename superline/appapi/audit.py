"""Write structured service audit records without including HTTP bodies."""
import gzip
import json
import logging
import os
import time
from contextlib import nullcontext
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

from starlette.exceptions import HTTPException
from starlette.routing import Route

from ..config import CONFIG

log = logging.getLogger(__name__)
_write_lock = Lock()


def record(kind, **fields):
    target = CONFIG.home / "logs" / "superline.log"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with _write_lock, target.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"kind": kind, **fields}, ensure_ascii=False) + "\n")
    except OSError:
        log.exception("audit log is unavailable")


def _owned_by(line, patient):
    try:
        entry = json.loads(line)
    except ValueError:
        return False
    return isinstance(entry, dict) and entry.get("patient") == patient


def _remove_from(path, patient):
    compressed = path.suffix == ".gz"
    opener = gzip.open if compressed else open
    try:
        source = opener(path, "rb")
    except FileNotFoundError:
        return
    temporary = None
    try:
        with source, NamedTemporaryFile(dir=path.parent, prefix=".audit-", delete=False) as target:
            temporary = Path(target.name)
            os.fchmod(target.fileno(), os.fstat(source.fileno()).st_mode & 0o777)
            changed = False
            writer = gzip.GzipFile(fileobj=target, mode="wb", filename="") if compressed else nullcontext(target)
            with writer as stream:
                for line in source:
                    if _owned_by(line, patient):
                        changed = True
                    else:
                        stream.write(line)
        if changed:
            temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def remove_patient(patient):
    """Purge the active audit log and its numbered rotations without losing concurrent writes."""
    target = CONFIG.home / "logs" / "superline.log"
    with _write_lock:
        _remove_from(target, patient)
        for path in target.parent.glob(f"{target.name}.*"):
            rotation = path.name.removeprefix(f"{target.name}.").removesuffix(".gz")
            if rotation.isdecimal():
                _remove_from(path, patient)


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
