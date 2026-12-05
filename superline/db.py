"""SQLite access: one connection per thread, WAL, schema applied once per file."""
from __future__ import annotations

import contextlib
import sqlite3
import threading
from pathlib import Path

from . import bus, clock
from .config import CONFIG

_local = threading.local()
_applied: set[str] = set()
SCHEMA = Path(__file__).with_name("db_schema.sql")


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    path = str(path or CONFIG.db_path)
    conns = getattr(_local, "conns", None)
    if conns is None:
        conns = _local.conns = {}
    conn = conns.get(path)
    if conn is None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        if path not in _applied or path == ":memory:":
            conn.executescript(SCHEMA.read_text(encoding="utf-8"))
            if "reminder_id" not in {row[1] for row in conn.execute("PRAGMA table_info(inbox)")}:
                conn.execute("ALTER TABLE inbox ADD COLUMN reminder_id INTEGER")  # Round 3: native reminders reconcile by id
            if "repeat_every" not in {row[1] for row in conn.execute("PRAGMA table_info(reminders)")}:
                conn.execute("ALTER TABLE reminders ADD COLUMN repeat_every TEXT")  # R29: daily and weekly reminders
            if "sim_time" not in {row[1] for row in conn.execute("PRAGMA table_info(model_calls)")}:
                conn.execute("ALTER TABLE model_calls ADD COLUMN sim_time TEXT")
            fact_columns = {row[1] for row in conn.execute("PRAGMA table_info(facts)")}
            if "lab_json" not in fact_columns:
                conn.execute("ALTER TABLE facts ADD COLUMN lab_json TEXT")
            if "observed_precision" not in fact_columns:
                conn.execute("ALTER TABLE facts ADD COLUMN observed_precision TEXT")
            if "process_id" not in {row[1] for row in conn.execute("PRAGMA table_info(realtime_calls)")}:
                conn.execute("ALTER TABLE realtime_calls ADD COLUMN process_id TEXT")
            recovery = {row[1] for row in conn.execute("PRAGMA table_info(account_recovery)")}
            if "code_ciphertext" not in recovery:
                conn.execute("ALTER TABLE account_recovery ADD COLUMN code_ciphertext BLOB")
            if "legacy_code_hash" not in recovery:
                conn.execute("ALTER TABLE account_recovery ADD COLUMN legacy_code_hash TEXT")
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS recovery_legacy_hash ON account_recovery(legacy_code_hash)")
            _applied.add(path)
        conns[path] = conn
    return conn


def once(conn: sqlite3.Connection, name: str, repair) -> bool:
    """Run a one-time data repair and record it in `repairs_done`, so later starts skip it. Repairs that rescan big
    tables on every start made restarts slow (2026-12-02: 11.6 s of a 22.6 s start, far more on a busy host)."""
    if conn.execute("SELECT 1 FROM repairs_done WHERE name=?", (name,)).fetchone():
        return False
    repair(conn)
    conn.execute("INSERT OR IGNORE INTO repairs_done(name, at) VALUES (?, ?)", (name, clock.real.iso()))
    return True


@contextlib.contextmanager
def tx(conn: sqlite3.Connection | None = None):
    conn = conn or connect()
    conn.execute("BEGIN IMMEDIATE")
    before = conn.total_changes
    try:
        yield conn
        if conn.total_changes != before:
            clock.save(conn)
            bus.save(conn)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def close_all() -> None:
    for c in getattr(_local, "conns", {}).values():
        c.close()
    _local.conns = {}
