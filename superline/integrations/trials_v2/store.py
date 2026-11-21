"""Package-owned SQLite tables in the main service database."""
from contextlib import contextmanager
from pathlib import Path
import json

from ... import db
from ...config import ROOT
from .records import DISPLAY_FIELDS, EXTRAS, dump, merge, normalize, trial_id

SEED = ROOT / "data" / "trials.v2.json"

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS trial_v2(
        trial_id TEXT PRIMARY KEY, payload TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS trial_v2_titles(
        trial_id TEXT NOT NULL, title_hash TEXT NOT NULL, title_zh TEXT NOT NULL,
        PRIMARY KEY(trial_id, title_hash))""",
    """CREATE TABLE IF NOT EXISTS trial_v2_translations(
        trial_id TEXT NOT NULL, cache_key TEXT NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY(trial_id, cache_key))""",
    """CREATE TABLE IF NOT EXISTS trial_v2_screenings(
        patient TEXT NOT NULL, trial_id TEXT NOT NULL, cache_key TEXT NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY(patient, trial_id))""",
    """CREATE TABLE IF NOT EXISTS trial_v2_state(
        key TEXT PRIMARY KEY, value TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS trial_v2_runs(
        id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT,
        operation TEXT NOT NULL, daily_slot TEXT, result TEXT)""",
)


class Store:
    def __init__(self, conn=None):
        self.conn = db.connect() if conn is None else conn
        for statement in SCHEMA:
            self.conn.execute(statement)

    @contextmanager
    def _transaction(self):
        # An independent maintenance process must not checkpoint its own simulation clock.
        self.conn.execute("SAVEPOINT trial_v2_write")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK TO trial_v2_write")
            raise
        finally:
            self.conn.execute("RELEASE trial_v2_write")

    def _state(self, key):
        result = self.conn.execute("SELECT value FROM trial_v2_state WHERE key=?", (key,)).fetchone()
        return result[0] if result else None

    def _set_state(self, key, value):
        self.conn.execute("INSERT OR REPLACE INTO trial_v2_state VALUES (?, ?)", (key, value))

    def watermark(self):
        return self._state("ct_watermark")

    def refresh_checkpoint(self):
        return json.loads(self._state("registry_refresh") or "{}")

    def save_refresh_checkpoint(self, checkpoint):
        self._set_state("registry_refresh", dump(checkpoint))

    def get(self, value):
        try:
            tid = trial_id(value)
        except ValueError:
            return None
        result = self.conn.execute("SELECT payload FROM trial_v2 WHERE trial_id=?", (tid,)).fetchone()
        return json.loads(result[0]) if result else None

    def rows(self):
        return [json.loads(row[0]) for row in self.conn.execute("SELECT payload FROM trial_v2 ORDER BY trial_id")]

    def _upsert(self, items, *, seed=False):
        before, combined = {}, {}
        for item in items:
            row = normalize(item)
            removed = item.get("removed_fields")
            if isinstance(removed, (list, tuple)):
                row["removed_fields"] = [key for key in (*DISPLAY_FIELDS[3:], *EXTRAS) if key in removed]
            tid = row["trial_id"]
            if tid not in combined:
                before[tid] = combined[tid] = self.get(tid)
            combined[tid] = merge(combined[tid], row, seed=seed)
        added = updated = 0
        for tid, item in combined.items():
            if item != before[tid]:
                self.conn.execute("INSERT OR REPLACE INTO trial_v2 VALUES (?, ?)", (tid, dump(item)))
                added += before[tid] is None
                updated += before[tid] is not None
        return added, updated

    def upsert(self, items, *, watermark=None):
        with self._transaction():
            # Acquire the write lock before reading the merge bases.
            self.conn.execute("INSERT OR IGNORE INTO trial_v2_state VALUES ('initialized', '1')")
            counts = self._upsert(items)
            if watermark and watermark > (self.watermark() or ""):
                self._set_state("ct_watermark", watermark)
            return counts

    def import_seed(self, path: Path = SEED, *, once=False):
        marker = "bundled_seed"
        if once and self._state(marker):
            return 0, 0
        items = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(items, list):
            raise ValueError("trial seed must be a JSON array")
        with self._transaction():
            if once:
                claim = self.conn.execute("INSERT OR IGNORE INTO trial_v2_state VALUES (?, '1')", (marker,))
                if not claim.rowcount:
                    return 0, 0
            else:
                self.conn.execute("INSERT OR IGNORE INTO trial_v2_state VALUES ('initialized', '1')")
            return self._upsert(items, seed=True)

    def translated(self, tid, title_hash):
        row = self.conn.execute("SELECT title_zh FROM trial_v2_titles WHERE trial_id=? AND title_hash=?",
                                (tid, title_hash)).fetchone()
        return row[0] if row else None

    def save_translation(self, tid, title_hash, text):
        self.conn.execute("INSERT OR REPLACE INTO trial_v2_titles VALUES (?, ?, ?)", (tid, title_hash, text))

    def translated_fields(self, tid, cache_key):
        row = self.conn.execute("SELECT payload FROM trial_v2_translations WHERE trial_id=? AND cache_key=?",
                                (tid, cache_key)).fetchone()
        return json.loads(row[0]) if row else None

    def save_translated_fields(self, tid, cache_key, fields):
        self.conn.execute("INSERT OR REPLACE INTO trial_v2_translations VALUES (?, ?, ?)",
                          (tid, cache_key, dump(fields)))

    def assessment(self, patient, tid, cache_key):
        row = self.conn.execute("SELECT payload FROM trial_v2_screenings WHERE patient=? AND trial_id=? AND cache_key=?",
                                (patient, tid, cache_key)).fetchone()
        return json.loads(row[0]) if row else None

    def save_assessment(self, patient, tid, cache_key, result):
        self.conn.execute("INSERT OR REPLACE INTO trial_v2_screenings VALUES (?, ?, ?, ?)",
                          (patient, tid, cache_key, dump(result)))

    def start_run(self, stamp, operation, slot=None):
        # Several live operations can alternate batches.
        return self.conn.execute("INSERT INTO trial_v2_runs(started_at, operation, daily_slot) VALUES (?, ?, ?)",
                                 (stamp, operation, slot)).lastrowid

    def finish_abandoned_runs(self, stamp):
        self.conn.execute("UPDATE trial_v2_runs SET finished_at=?, result=? WHERE finished_at IS NULL",
                          (stamp, dump({"failed": 1, "errors": {"interrupted": 1}})))

    def finish_run(self, run_id, stamp, result):
        self.conn.execute("UPDATE trial_v2_runs SET finished_at=?, result=? WHERE id=?", (stamp, dump(result), run_id))

    def last_daily_slot(self):
        row = self.conn.execute("""SELECT max(daily_slot) FROM trial_v2_runs
                               WHERE finished_at IS NOT NULL AND COALESCE(
                                   json_extract(result, '$.retry_pending'),
                                   EXISTS (
                                       SELECT 1 FROM json_each(result, '$.errors') AS failure
                                       WHERE failure.key NOT LIKE '%:missing_key'
                                   )
                               ) = 0""").fetchone()
        return row[0]

    def status(self):
        return [{**dict(row), "result": json.loads(row["result"]) if row["result"] else None}
                for row in self.conn.execute("SELECT * FROM trial_v2_runs ORDER BY id DESC LIMIT 10")]
