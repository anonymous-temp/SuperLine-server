"""Delete everything one patient owns in the service database, discovered from the schema.

A table is patient-owned when it has a `patient` column. Rows without one are found through the keys a
patient-owned row hands out: trial jobs (`job_id`) and uploaded documents (`doc_id`). Nothing here names a table
by hand except the one exclusion below, so a table added later is purged without touching this module.

Used by the operator reseed (inside the server) and by `scripts/purge_patient.py` (offline, any database file).
"""
from __future__ import annotations

import re
import json
import sqlite3
from pathlib import Path

from . import ids

# Tracks platform-side projects that still have to be stopped and deleted; the server's cleanup worker owns these rows
# and deletes them once the platform resource is gone. Removing them here would leak the platform project.
KEEP = {"trial_project_cleanup"}
# Columns that carry a key handed out by a patient-owned row: child rows elsewhere are the patient's too.
CHILD_KEYS = ("job_id", "doc_id")
DOC_ID = re.compile(r"doc_[0-9a-f]{32}")


def _tables(conn) -> dict[str, list[str]]:
    names = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    return {name: [col[1] for col in conn.execute(f'PRAGMA table_info("{name}")')] for name in names}


def plan(conn: sqlite3.Connection, patient: str) -> dict:
    """{"tables": {table: count}, "keys": {column: [values]}, "uploads": [doc ids]} without changing anything."""
    if not ids.PATIENT_RE.fullmatch(patient or ""):
        raise ValueError(f"bad patient id {patient!r}")
    tables = _tables(conn)
    keys: dict[str, set[str]] = {key: set() for key in CHILD_KEYS}
    counts: dict[str, int] = {}
    for table, cols in tables.items():
        if "patient" not in cols or table in KEEP:
            continue
        counts[table] = conn.execute(f'SELECT count(*) FROM "{table}" WHERE patient=?', (patient,)).fetchone()[0]
        for key in CHILD_KEYS:
            if key in cols:
                keys[key].update(row[0] for row in conn.execute(
                    f'SELECT "{key}" FROM "{table}" WHERE patient=? AND "{key}" IS NOT NULL', (patient,)))
        if table == "uploads":
            keys["doc_id"].update(row[0] for row in conn.execute("SELECT id FROM uploads WHERE patient=?", (patient,)))
    for table, cols in tables.items():
        if "patient" in cols or table in KEEP:
            continue
        for key in CHILD_KEYS:
            if key in cols and keys[key]:
                values = sorted(keys[key])
                marks = ",".join("?" * len(values))
                counts[table] = counts.get(table, 0) + conn.execute(
                    f'SELECT count(*) FROM "{table}" WHERE "{key}" IN ({marks})', values).fetchone()[0]
    return {"tables": counts, "keys": {key: sorted(values) for key, values in keys.items()},
            "uploads": sorted(doc for doc in keys["doc_id"] if DOC_ID.fullmatch(doc))}


def purge(conn: sqlite3.Connection, patient: str, *, uploads_dir: Path | None = None, rotate_page_key=True) -> dict:
    """Delete the patient's rows (children first) inside the caller's transaction and return the plan executed.
    Upload files are removed from `uploads_dir` when it is given."""
    found = plan(conn, patient)
    tables = _tables(conn)
    for table, cols in tables.items():
        if "patient" in cols or table in KEEP:
            continue
        for key in CHILD_KEYS:
            values = found["keys"].get(key)
            if key in cols and values:
                conn.execute(f'DELETE FROM "{table}" WHERE "{key}" IN ({",".join("?" * len(values))})', values)
    # A fact may supersede another fact of the same patient; drop the links before the rows.
    if "facts" in tables:
        conn.execute("UPDATE facts SET supersedes=NULL WHERE patient=? AND supersedes IS NOT NULL", (patient,))
    for table, cols in tables.items():
        if "patient" in cols and table not in KEEP:
            conn.execute(f'DELETE FROM "{table}" WHERE patient=?', (patient,))
    if "frontier_items" in tables and "relevance_json" in tables["frontier_items"]:
        for item_id, raw in conn.execute("SELECT item_id,relevance_json FROM frontier_items WHERE relevance_json IS NOT NULL"):
            decisions = json.loads(raw)
            kept = {key: value for key, value in decisions.items() if not key.startswith(patient + ":")}
            if kept != decisions:
                conn.execute("UPDATE frontier_items SET relevance_json=? WHERE item_id=?", (json.dumps(kept), item_id))
    # Change only this subject's legacy link-signing key. Other signed patient links stay valid.
    if rotate_page_key and "page_key_rotations" in tables:
        conn.execute("INSERT OR REPLACE INTO page_key_rotations VALUES (?, hex(randomblob(32)))", (patient,))
    if uploads_dir is not None:
        for doc in found["uploads"]:
            (uploads_dir / doc).unlink(missing_ok=True)
    return found
