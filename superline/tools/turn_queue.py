"""SQLite outbox for finished turns. One worker runs for the single-process server."""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict
from datetime import datetime
from time import time

from .. import clock, db, ledger
from ..integrations.base import Unavailable
from ..integrations.memory import EpisodeCandidate, MemoryRejected, patient_messages
from . import memory, memory_items, memory_mirror

RETRY_DELAYS = (5.0, 10.0, 20.0, 40.0)
VERIFY_DELAYS = (30.0, 60.0, 120.0, 300.0, 600.0, 1800.0)
log = logging.getLogger(__name__)
_wake: asyncio.Event | None = None


def _table(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS memory_turn_queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        patient TEXT NOT NULL, request_id TEXT NOT NULL, messages TEXT, candidate TEXT,
        status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt REAL NOT NULL, platform_accepted INTEGER NOT NULL DEFAULT 0, record_ids TEXT,
        readable INTEGER NOT NULL DEFAULT 0, verify_after REAL, verify_attempts INTEGER NOT NULL DEFAULT 0,
        UNIQUE(patient, request_id)
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS memory_turn_queue_ready
                    ON memory_turn_queue(next_attempt) WHERE status='queued'""")
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(memory_turn_queue)")}
    for name, definition in (("candidate", "TEXT"), ("platform_accepted", "INTEGER NOT NULL DEFAULT 0"),
                             ("record_ids", "TEXT"), ("readable", "INTEGER NOT NULL DEFAULT 0"),
                             ("verify_after", "REAL"), ("verify_attempts", "INTEGER NOT NULL DEFAULT 0")):
        if name not in columns:
            conn.execute(f"ALTER TABLE memory_turn_queue ADD COLUMN {name} {definition}")
    if "verify_after" not in columns:
        conn.execute("""UPDATE memory_turn_queue SET verify_after=?
                       WHERE status='succeeded' AND candidate IS NOT NULL""", (time() + VERIFY_DELAYS[0],))
    conn.execute("""CREATE INDEX IF NOT EXISTS memory_turn_queue_readback
                    ON memory_turn_queue(verify_after) WHERE verify_after IS NOT NULL""")
    return conn


def _said_at(value, now):
    try:
        if isinstance(value, str):
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=clock.TZ)
        else:
            seconds = value / 1000 if abs(value) >= 1e11 else value
            stamp = datetime.fromtimestamp(seconds, clock.TZ)
    except (ValueError, OverflowError, OSError):
        stamp = now
    return clock.real.iso(min(stamp, now))


def enqueue(patient, request_id, turn, args_hash):
    with db.tx() as conn:
        previous = ledger.replay(conn, patient, request_id, "turns", args_hash)
        if previous is not None:
            return {"queued": True, "duplicate": True}
        if memory_mirror.blocked(memory_mirror.state(patient, conn)):
            raise ledger.RuleError("unavailable", "正在清除记忆，请稍后再试。", retry=True)
        now = clock.real.now()
        messages = [{"role": "user", "text": message["text"].strip(), "ts": _said_at(message["ts"], now)}
                    for message in patient_messages(turn)] if memory_items.enabled(patient, conn) else []
        _table(conn).execute(
            """INSERT INTO memory_turn_queue(patient,request_id,messages,status,next_attempt)
               VALUES (?,?,?,?,?)""",
            (patient, request_id, json.dumps(messages, ensure_ascii=False) if messages else None,
             "queued" if messages else "skipped", time()),
        )
        ledger.remember(conn, patient, request_id, "turns", args_hash, {"queued": True})
    if _wake is not None:
        _wake.set()
    return {"queued": True}


def clear(conn, patient):
    _table(conn).execute("DELETE FROM memory_turn_queue WHERE patient=?", (patient,))


def stats():
    counts = dict.fromkeys(("queued", "succeeded", "failed", "skipped", "retries"), 0)
    for row in _table(db.connect()).execute(
        """SELECT status, count(*) AS count, sum(max(attempts - 1, 0)) AS retries
           FROM memory_turn_queue GROUP BY status"""
    ):
        status = "failed" if row["status"] == "rejected" else row["status"]
        counts[status] += row["count"]
        counts["retries"] += row["retries"]
    stages = dict(db.connect().execute(
        """SELECT count(*) AS enqueued,
                  coalesce(sum(platform_accepted=1 OR candidate IS NOT NULL OR status='succeeded'), 0) AS platform_accepted,
                  coalesce(sum(status='succeeded'), 0) AS platform_confirmed,
                  coalesce(sum(readable), 0) AS readable
           FROM memory_turn_queue""").fetchone())
    finished = counts["succeeded"] + counts["failed"]
    return {**counts, **stages, "success_rate": counts["succeeded"] / finished if finished else None,
            "readable_rate": stages["readable"] / stages["enqueued"] if stages["enqueued"] else None}


async def _submit(conn, row):
    patient, request_id = row["patient"], row["request_id"]
    attempts = row["attempts"] + 1
    status = "queued"
    candidate_json = row["candidate"]
    accepted = row["platform_accepted"]
    record_ids = row["record_ids"]

    def save_candidate(candidate):
        nonlocal candidate_json, accepted
        accepted = 1
        candidate_json = json.dumps(asdict(candidate))
        updated = conn.execute("UPDATE memory_turn_queue SET candidate=?,platform_accepted=1 WHERE id=?",
                               (candidate_json, row["id"]))
        if not updated.rowcount:
            raise Unavailable("queued memory turn was cleared before confirmation")

    try:
        candidate = EpisodeCandidate(**json.loads(candidate_json)) if candidate_json else None
        result = await memory.submit_turn_for(patient, json.loads(row["messages"]), request_id=request_id,
                                              candidate=candidate, save_candidate=save_candidate)
        accepted = int(bool(accepted or result.get("accepted")))
        if result.get("record_ids"):
            record_ids = json.dumps(result["record_ids"])
        if memory.turn_confirmed(result):
            status = "succeeded"
        elif not result.get("accepted"):
            status = "skipped"
    except MemoryRejected as exc:
        log.info("platform rejected a queued memory turn patient=%s code=%s", patient, exc.code)
        status = "rejected"
    except Unavailable:
        log.info("queued memory turn temporarily unavailable patient=%s attempt=%d", patient, attempts)
    except Exception:
        log.exception("queued memory turn failed patient=%s attempt=%d", patient, attempts)
    delay_index = (attempts - 1) % (len(RETRY_DELAYS) + 1)
    if status == "queued" and delay_index == len(RETRY_DELAYS):
        status = "failed"
    next_attempt = time() + (RETRY_DELAYS[delay_index] if status == "queued" else 0)
    # Retain the receipt if the earlier checkpoint write failed. A reset may already have deleted the row.
    conn.execute(
        """UPDATE memory_turn_queue SET status=?, attempts=?, next_attempt=?, messages=?, candidate=?,
                  platform_accepted=?, record_ids=?, verify_after=? WHERE id=?""",
        (status, attempts, next_attempt, row["messages"] if status in {"queued", "failed"} else None,
         candidate_json, accepted, record_ids,
         time() + (0 if record_ids else VERIFY_DELAYS[0]) if status == "succeeded" and (record_ids or candidate_json) else None,
         row["id"]),
    )


async def _verify(conn, row):
    ids = []
    readable = False

    def save_ids(record_ids):
        nonlocal ids
        ids = record_ids
        conn.execute("UPDATE memory_turn_queue SET record_ids=? WHERE id=?", (json.dumps(ids), row["id"]))

    try:
        ids = json.loads(row["record_ids"] or "[]")
        candidate = EpisodeCandidate(**json.loads(row["candidate"])) if row["candidate"] else None
        readable = await memory.verify_turn_for(row["patient"], ids, candidate, save_ids)
    except (Unavailable, MemoryRejected):
        log.info("queued memory turn readback unavailable patient=%s", row["patient"])
    except Exception:
        log.exception("queued memory turn readback failed patient=%s", row["patient"])
    attempts = row["verify_attempts"] + 1
    next_check = time() + VERIFY_DELAYS[attempts] if not readable and attempts < len(VERIFY_DELAYS) else None
    conn.execute("""UPDATE memory_turn_queue SET record_ids=?, readable=?, verify_after=?, verify_attempts=?
                    WHERE id=?""", (json.dumps(ids), int(readable), next_check, attempts, row["id"]))


async def run():
    global _wake
    wake = _wake = asyncio.Event()
    conn = _table(db.connect())
    try:
        # A service restart gives exhausted transient failures another bounded retry cycle.
        conn.execute("UPDATE memory_turn_queue SET status='queued', next_attempt=? WHERE status='failed'", (time(),))
        while True:
            wake.clear()
            candidates = [
                conn.execute("""SELECT *, next_attempt AS due FROM memory_turn_queue
                                WHERE status='queued' ORDER BY due, id LIMIT 1""").fetchone(),
                conn.execute("""SELECT *, verify_after AS due FROM memory_turn_queue
                                WHERE verify_after IS NOT NULL ORDER BY due, id LIMIT 1""").fetchone(),
            ]
            row = min((row for row in candidates if row is not None), key=lambda row: (row["due"], row["id"]), default=None)
            delay = max(0, row["due"] - time()) if row else None
            if row and delay == 0:
                operation = _submit if row["status"] == "queued" else _verify
                await operation(conn, row)
                continue
            try:
                await asyncio.wait_for(wake.wait(), timeout=delay)
            except TimeoutError:
                pass
    finally:
        _wake = None
