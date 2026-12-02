"""A file of the restored population state, so a start replays only the transitions written after it.

What the file holds: the replay image at one `transitions` rowid R, that is the generated baseline
(`population.npz`, after the start's `glucose_since` adjustment) with the last transition at or below R of every
(patient, field) written by `Population._write`. Only the columns some transition has written are stored; every other
column equals the baseline, which the start loads anyway. Beside them: `_observed`, `_text`, R, the transition at R
(the anchor), the purge-log sequence the file reflects, and the "dirty" patients whose live state was not their replay
image when the file was taken. A start rebuilds dirty patients from the baseline and their own transitions.

Derived state is rebuilt on every start and is not stored: traits (`refresh_traits`), counters, groups, layout counts,
the stream, the engine, and patients outside the cohort placed from their ledgers.

Live state differs from the replay image in four known ways, each handled where it arises (keep this list current
when adding a write that is not journaled):
- the weekly course step moves a marker without a transition (`engine.drift_fields`): the snapshot stores the
  journaled value kept beside it, so a restart drops the drift exactly as a full replay does;
- a rolled-back population transaction writes back `_read` values, which are rounded: those patients are dirty;
- deleted transitions (operator reseed, account deletion, an offline purge): a trigger logs the patient in
  `population_purges`; patients purged after the process started are dirty;
- derived columns (traits) and the start adjustment of `glucose_since`: recomputed on start.

A start uses the file only when its stamp matches (format, replay code, population size, seed, baseline, array names,
dtypes and shapes), it comes from the same database (`meta.population.db_id`), the anchor row is unchanged (the table
was not restored, vacuumed or reused below R) and the purge log has not been restored or pruned past it. Otherwise it
replays the whole table, as before. Bump FORMAT when the file's contents or their meaning change.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import sqlite3
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

FORMAT = 1
FILE = "population-state.npz"
PREFIX = "array:"

PURGE_LOG = """
CREATE TABLE IF NOT EXISTS population_purges (seq INTEGER PRIMARY KEY AUTOINCREMENT, subject TEXT NOT NULL UNIQUE);
CREATE TRIGGER IF NOT EXISTS population_purge_deleted AFTER DELETE ON transitions BEGIN
  INSERT OR REPLACE INTO population_purges(subject) VALUES (OLD.patient);
END;
CREATE TRIGGER IF NOT EXISTS population_purge_updated AFTER UPDATE ON transitions BEGIN
  INSERT OR REPLACE INTO population_purges(subject) VALUES (OLD.patient);
  INSERT OR REPLACE INTO population_purges(subject) VALUES (NEW.patient);
END;
INSERT OR IGNORE INTO meta(key, value) VALUES ('population.db_id', lower(hex(randomblob(16))));
"""
# The column is not called `patient`, so `purge.purge` (which finds patient rows by that column) does not erase the
# record of its own deletion. A written snapshot prunes the rows it no longer needs.
COVER = """
SELECT m.r, t.event_id, t.patient, t.field, t.new, t.sim_time,
       (SELECT seq FROM sqlite_sequence WHERE name = 'population_purges')
FROM (SELECT max(rowid) AS r FROM transitions) AS m LEFT JOIN transitions AS t ON t.rowid = m.r
"""
ANCHOR = "SELECT event_id, patient, field, new, sim_time FROM transitions WHERE rowid = ?"
# Inner scans are pinned to rowid ranges and the (patient, field) index respectively.
TAIL = ("SELECT patient, field, new FROM transitions WHERE rowid IN "
        "(SELECT max(rowid) FROM transitions NOT INDEXED WHERE rowid > ? GROUP BY patient, field) ORDER BY rowid")
PATIENT = ("SELECT patient, field, new FROM transitions WHERE rowid IN "
           "(SELECT max(rowid) FROM transitions WHERE patient = ? GROUP BY field) ORDER BY rowid")


class Unusable(Exception):
    """The file cannot stand in for a full replay; the message says why, for the start log."""


@dataclass
class Taken:
    """What `Population.take_snapshot` copied under the state lock."""
    seq: int
    key: tuple
    meta: dict
    columns: dict
    observed: bytes
    text: bytes
    db_file: str = ""
    taken_ms: float = 0.0
    result: dict = field(default_factory=dict)


@dataclass
class Loaded:
    meta: dict
    columns: dict
    observed: list
    text: list


def prepare(conn):
    conn.executescript(PURGE_LOG)


def _meta_value(conn, key):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def database_id(conn):
    return _meta_value(conn, "population.db_id")


def purge_seq(conn):
    row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'population_purges'").fetchone()
    return int(row[0]) if row else 0


def purged_between(conn, after, upto=None):
    """Patients whose transitions were deleted or changed with a purge-log sequence in (after, upto]."""
    if upto is None:
        rows = conn.execute("SELECT subject FROM population_purges WHERE seq > ?", (after,))
    else:
        rows = conn.execute("SELECT subject FROM population_purges WHERE seq > ? AND seq <= ?", (after, upto))
    return {row[0] for row in rows}


def cover(conn):
    """(R, anchor, purge sequence), read in one statement so the three describe the same database state."""
    rowid, *anchor, seq = conn.execute(COVER).fetchone()
    return int(rowid or 0), (anchor if rowid else None), int(seq or 0)


def check_database(conn, meta):
    """Raise Unusable unless the database still holds, unchanged, every transition the file covers."""
    if database_id(conn) != meta["database"]:
        raise Unusable("written for another database")
    covered = meta["covered"]
    top = conn.execute("SELECT max(rowid) FROM transitions").fetchone()[0] or 0
    if covered > top:
        raise Unusable(f"covers rowid {covered} but the table ends at {top} (database restored?)")
    if covered and list(conn.execute(ANCHOR, (covered,)).fetchone() or ()) != meta["anchor"]:
        raise Unusable(f"transition {covered} is gone or changed (database restored, vacuumed, purged or rows reused)")
    if purge_seq(conn) < meta["purge_seq"]:
        raise Unusable("purge log is older than the snapshot (database restored?)")
    pruned = int(_meta_value(conn, "population.purges_pruned") or 0)
    if pruned > meta["purge_seq"]:
        raise Unusable("purge log was pruned past the snapshot")


def code_digest(*functions):
    """A digest of the source of the replay code, so a change to how a row is applied retires older files."""
    digest = hashlib.sha256()
    for function in functions:
        try:
            digest.update(inspect.getsource(function).encode())
        except (OSError, TypeError):
            digest.update(function.__qualname__.encode())
    return digest.hexdigest()[:16]


def file_digest(path):
    """sha256 of a file, or None when it is absent."""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
    except FileNotFoundError:
        return None
    return digest.hexdigest()


def stamp(arrays, *, seed, baseline, replay):
    return {
        "format": FORMAT, "replay": replay, "n": len(arrays["level"]), "doctors": len(arrays["doctor_dept"]),
        "seed": int(seed), "baseline": baseline,
        "arrays": {name: [column.dtype.str, list(column.shape)] for name, column in sorted(arrays.items())},
    }


def _bytes(text):
    return np.frombuffer(text, dtype=np.uint8)


def _fsync_dir(path):
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _prune(db_file, upto):
    """Drop purge-log rows the written file no longer needs and record how far the log was pruned."""
    if not db_file or upto <= 0:
        return
    conn = sqlite3.connect(db_file, timeout=30, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM population_purges WHERE seq <= ?", (upto,))
        conn.execute(
            "INSERT INTO meta(key, value) VALUES ('population.purges_pruned', ?) ON CONFLICT(key) DO UPDATE "
            "SET value = CAST(max(CAST(value AS INTEGER), CAST(excluded.value AS INTEGER)) AS TEXT)", (str(upto),))
        conn.execute("COMMIT")
    finally:
        conn.close()


class Store:
    """The snapshot file of one service home. `baseline` identifies the generated arrays the file builds on."""

    def __init__(self, path, baseline):
        self.path = Path(path)
        self.baseline = baseline
        self._lock = threading.Lock()  # Held while writing.
        self._seq_lock = threading.Lock()  # Never held across I/O: taken under the population lock.
        self._issued = 0
        self._written = 0

    def next_seq(self):
        """Order of copies taken for this file, so an older copy never replaces a newer one."""
        with self._seq_lock:
            self._issued += 1
            return self._issued

    def clear_temporary(self):
        """Remove temporary files a killed writer left behind."""
        for temp in self.path.parent.glob(self.path.name + ".*.tmp"):
            temp.unlink(missing_ok=True)

    def read(self):
        """The file's contents, or Unusable with the reason."""
        try:
            with np.load(self.path, allow_pickle=False) as npz:
                meta = json.loads(npz["meta"].tobytes())
                if meta.get("stamp", {}).get("format") != FORMAT:
                    raise Unusable(f"format {meta.get('stamp', {}).get('format')} is not {FORMAT}")
                columns = {name[len(PREFIX):]: npz[name] for name in npz.files if name.startswith(PREFIX)}
                observed = json.loads(npz["observed"].tobytes())
                text = json.loads(npz["text"].tobytes())
        except FileNotFoundError:
            raise Unusable("no snapshot file") from None
        except Unusable:
            raise
        except Exception as exc:  # A torn, truncated or foreign file is a reason to replay, never to stop.
            raise Unusable(f"unreadable ({type(exc).__name__}: {exc})") from exc
        if sorted(columns) != meta.get("columns"):
            raise Unusable("stored columns do not match the file's own list")
        return Loaded(meta, columns, observed, text)

    def write(self, taken):
        """Write atomically (temporary file, fsync, rename, fsync of the directory), then prune the purge log.

        Runs off the event loop. A copy taken before the last written one is not written over it."""
        with self._lock:
            if taken.seq <= self._written:
                return {"outcome": "superseded"}
            began = time.perf_counter()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temp = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name + ".", suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as handle:
                    np.savez(handle, meta=_bytes(json.dumps(taken.meta, ensure_ascii=False).encode()),
                             observed=_bytes(taken.observed), text=_bytes(taken.text),
                             **{PREFIX + name: column for name, column in taken.columns.items()})
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp, self.path)
            except BaseException:
                Path(temp).unlink(missing_ok=True)
                raise
            _fsync_dir(self.path.parent)
            self._written = taken.seq
            size = self.path.stat().st_size
            seconds = time.perf_counter() - began
        pruned = None
        try:
            _prune(taken.db_file, taken.meta["prune_upto"])
        except sqlite3.Error as exc:
            pruned = f"{type(exc).__name__}: {exc}"  # The file stays valid; the next write prunes again.
        return {"outcome": "written", "bytes": size, "write_seconds": round(seconds, 3),
                **({"prune_error": pruned} if pruned else {})}
