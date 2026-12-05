"""Resume confirmed deletions across timeouts and process restarts."""
import asyncio
import logging
from collections import Counter
from contextlib import contextmanager

from starlette.requests import Request

from . import auth, bus, db, installations, purge, seeds
from .config import CONFIG

log = logging.getLogger(__name__)
_active = Counter()
_idle = {}
_jobs = {}


@contextmanager
def patient_work(patient):
    """Track work admitted before the account was closed to new requests."""
    _active[patient] += 1
    try:
        yield
    finally:
        _active[patient] -= 1
        if not _active[patient]:
            del _active[patient]
            if event := _idle.pop(patient, None):
                event.set()


class DrainMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        patient = None
        if scope["type"] == "http" and scope["path"] != "/app/v1/account/delete":
            request = Request(scope)
            token = installations.bearer(request.headers.get("authorization"))
            if token:
                patient = installations.resolve(token)
            elif scope["path"].startswith("/m/"):
                owner = auth.page_patient(request)
                if owner and installations.page_key(owner):
                    patient = owner
        if patient:
            with patient_work(patient):
                await self.app(scope, receive, send)
        else:
            await self.app(scope, receive, send)


def request_deletion(token):
    key = installations.digest(token)
    with db.tx() as conn:
        row = conn.execute("SELECT owner FROM installations WHERE digest=?", (key,)).fetchone()
        if not row:
            retired = conn.execute("SELECT reason FROM retired_installations WHERE digest=?", (key,)).fetchone()
            return ("deleted", None) if retired and retired[0] == "deleted" else ("invalid", None)
        conn.execute("INSERT OR IGNORE INTO account_deletions VALUES (?)", (key,))
    return "pending", start(key, row["owner"])


async def _delete(key, patient):
    from .appapi import audit
    from .tools import memory, trials

    if _active[patient]:
        await _idle.setdefault(patient, asyncio.Event()).wait()
    with db.tx() as conn:
        reset = seeds.reset(conn, patient)
    if reset["jobs"]:
        await trials.after_patient_reset(reset["jobs"])
    if task := memory.start_reset(patient):
        await task
    if memory.reset_status(patient)[0] != "cleared":
        return False
    await memory.drain_patient_tasks(patient)
    await asyncio.to_thread(audit.remove_patient, patient)
    with db.tx() as conn:
        purge.purge(conn, patient, uploads_dir=CONFIG.home / "uploads", rotate_page_key=False)
        conn.execute("DELETE FROM page_key_rotations WHERE owner=?", (patient,))
        conn.execute("DELETE FROM installations WHERE digest=?", (key,))
        # The number binding (account_phones) went with the patient's rows; a code this phone asked for goes too.
        conn.execute("DELETE FROM sms_codes WHERE device=?", (key,))
        conn.execute("DELETE FROM account_deletions WHERE digest=?", (key,))
        conn.execute("INSERT INTO retired_installations VALUES (?,'deleted')", (key,))
    bus.forget_patient(patient)
    return True


def start(key, patient):
    if key in _jobs:
        return _jobs[key]
    task = _jobs[key] = asyncio.create_task(_delete(key, patient))

    def finished(done):
        _jobs.pop(key, None)
        if not done.cancelled() and (error := done.exception()):
            log.error("account deletion failed", exc_info=error)

    task.add_done_callback(finished)
    return task


async def resume():
    try:
        while True:
            rows = db.connect().execute(
                "SELECT d.digest,i.owner FROM account_deletions d JOIN installations i USING(digest)").fetchall()
            for key, patient in rows:
                start(key, patient)
            await asyncio.sleep(30)
    finally:
        tasks = list(_jobs.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
