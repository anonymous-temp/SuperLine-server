"""Durable patient-page snapshots and the cloud reset barrier."""
from __future__ import annotations

import json
from time import time

from .. import clock, db
from ..integrations.memory import CATEGORIES, _group


def _table(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS memory_mirror (
        patient TEXT PRIMARY KEY, snapshot TEXT NOT NULL DEFAULT '{}',
        revision INTEGER NOT NULL DEFAULT 0, reset_epoch INTEGER NOT NULL DEFAULT 0,
        synced_at TEXT, checked_at REAL, sync_error INTEGER NOT NULL DEFAULT 0,
        reset_status TEXT, reset_error TEXT
    )""")
    return conn


def patients():
    return [row[0] for row in _table(db.connect()).execute("SELECT patient FROM memory_mirror ORDER BY patient")]


def state(patient, conn=None):
    conn = _table(conn or db.connect())
    row = conn.execute("SELECT * FROM memory_mirror WHERE patient=?", (patient,)).fetchone()
    if row is None:
        return {"revision": 0, "reset_epoch": 0, "synced_at": None, "checked_at": None,
                "sync_error": False, "reset_status": None, "reset_error": None, "snapshot": {}}
    return {**dict(row), "snapshot": json.loads(row["snapshot"])}


def blocked(row):
    return row["reset_status"] in {"pending", "failed"}


def _write(conn, patient, **fields):
    columns = ", ".join(fields)
    values = ", ".join("?" for _ in fields)
    updates = ", ".join(f"{column}=excluded.{column}" for column in fields)
    conn.execute(f"INSERT INTO memory_mirror(patient, {columns}) VALUES (?, {values}) "
                 f"ON CONFLICT(patient) DO UPDATE SET {updates}", (patient, *fields.values()))


def active(snapshot):
    return [line for category in CATEGORIES for line in snapshot.get("groups", {}).get(category, [])]


def _snapshot(lines, forgotten):
    return json.dumps({"groups": _group(lines), "forgotten": forgotten}, ensure_ascii=False)


def _same_line(left, right):
    return left["line_id"] == right["line_id"] or (
        (left.get("pending") or right.get("pending"))
        and left.get("message_id") and left["message_id"] == right.get("message_id"))


def _words(text):
    return "".join((text or "").split())


def _with_provenance(line, old):
    # /forgotten may omit the date, original wording and category chosen by the patient.
    if old and not (line.get("source") or {}).get("date"):
        fields = ("source", "created_at", "message_id") + (("category",) if line.get("forgotten") else ())
        return {**line, **{key: old[key] for key in fields if old.get(key) is not None}}
    return line


def finish_pull(patient, revision, result=None, *, reset_epoch=None):
    with db.tx() as conn:
        row = state(patient, conn)
        if (blocked(row) or row["revision"] != revision
                or (reset_epoch is not None and row["reset_epoch"] != reset_epoch)):
            return False
        if result is None:
            _write(conn, patient, checked_at=time(), sync_error=1)
            return False
        previous = row["snapshot"]
        old_active = active(previous)
        old = {line["line_id"]: line for line in old_active + previous.get("forgotten", [])}
        remember_keys = {line.get("message_id"): line["remember_key"] for line in old_active
                         if line.get("message_id") and line.get("remember_key")}
        lines = []
        for line in active(result):
            key = old.get(line["line_id"], {}).get("remember_key") or remember_keys.get(line.get("message_id"))
            lines.append({**line, "remember_key": key} if key else line)
        forgotten = [_with_provenance(line, old.get(line["line_id"])) for line in result.get("forgotten", [])]
        materialized = {line["message_id"] for line in lines + forgotten if line.get("message_id")}
        known_ids = {line["line_id"] for line in lines + forgotten}
        # Two saves made from one sentence can come back as records that both name the first message, so the second
        # save's pending line matches no record by message (seen 2026-12-04: it stayed for good, and survived the
        # forgetting of its record). A pending line whose words an active record already holds is that record.
        held = {_words(line["text"]) for line in lines}
        lines += [line for line in old_active if line.get("pending")
                  and line["line_id"] not in known_ids and line.get("message_id") not in materialized
                  and _words(line["text"]) not in held]
        # Right after a local change the platform's list can come back without records it still holds (seen the same
        # day: empty for some seconds after a forget). A record missing from the first pull after a change is kept
        # once; missing from the next pull too, it is gone.
        if row["checked_at"] is None:
            answered = {line["line_id"] for line in lines + forgotten}
            rewritten = {line["message_id"] for line in active(result) if line.get("message_id")}
            lines += [{**line, "unconfirmed": True} for line in old_active if not line.get("pending")
                      and not line.get("unconfirmed") and line["line_id"] not in answered
                      and line.get("message_id") not in rewritten and _words(line["text"]) not in held]
        _write(conn, patient, snapshot=_snapshot(lines, forgotten), synced_at=clock.real.iso(),
               checked_at=time(), sync_error=0)
        return True


def change(patient, *, line=None, old_id=None, forgotten=False, statement=None):
    """Apply a confirmed mutation or a provisional remember receipt."""
    with db.tx() as conn:
        row = state(patient, conn)
        if blocked(row):
            return
        snapshot = row["snapshot"]
        lines, gone = active(snapshot), snapshot.get("forgotten", [])

        def matches(candidate):
            return (candidate["line_id"] == old_id or (line is not None and _same_line(line, candidate))
                    or (statement is not None and statement in (candidate["text"], (candidate.get("source") or {}).get("text"))))

        prior = next((candidate for candidate in lines + gone if matches(candidate)), None)
        if line and line.get("pending") and prior and not prior.get("pending"):
            # A sync can materialize the record before a retried remember returns its receipt.
            return
        lines = [candidate for candidate in lines if not matches(candidate)]
        gone = [candidate for candidate in gone if not matches(candidate)]
        if line is not None:
            (gone if forgotten else lines).insert(0, _with_provenance(line, prior))
        _write(conn, patient, snapshot=_snapshot(lines, gone), revision=row["revision"] + 1, checked_at=None)


def begin_reset(conn, patient):
    row = state(patient, conn)
    _write(conn, patient, snapshot="{}", revision=row["revision"] + 1, reset_epoch=row["reset_epoch"] + 1,
           synced_at=None, checked_at=None, sync_error=0, reset_status="pending", reset_error=None)


def finish_reset(patient, error):
    with db.tx() as conn:
        _write(conn, patient, reset_status="failed" if error else "cleared", reset_error=error)
