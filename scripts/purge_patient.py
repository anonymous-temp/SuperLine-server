"""Delete everything one patient owns in a Super-Line database: every table with a patient column (found from the
schema), their child rows keyed by trial job or uploaded document, and the upload files.

    python scripts/purge_patient.py PATIENT_ID --db /root/superline/var/superline.db --dry-run
    python scripts/purge_patient.py PATIENT_ID --db /root/superline/var/superline.db
    python scripts/purge_patient.py PATIENT_ID --db ... --platform-memory   # also delete his platform memory subject

Prints the row count per table. Without --db it uses the configured service database (SUPERLINE_HOME). Restart the
service afterwards: its in-process caches (memory mirror contexts, population arrays) still hold the old rows until
then. --platform-memory reads the platform credentials from SUPERLINE_SECRETS_DIR and never prints them.
"""
from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from superline import ids, purge  # noqa: E402


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


async def _delete_platform_subject(patient: str) -> str:
    from superline.integrations.memory import PlatformAdapter

    adapter = PlatformAdapter()
    try:
        await adapter.delete_subject(patient)
        return "deleted"
    finally:
        await adapter.aclose()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("patient")
    parser.add_argument("--db", type=Path, help="database file (default: the configured service database)")
    parser.add_argument("--uploads", type=Path, help="uploads directory (default: <db dir>/uploads)")
    parser.add_argument("--dry-run", action="store_true", help="count only, change nothing")
    parser.add_argument("--platform-memory", action="store_true", help="also delete the patient's platform memory subject")
    args = parser.parse_args(argv)
    if not ids.PATIENT_RE.fullmatch(args.patient):
        parser.error("patient id must be P followed by six digits")
    if args.db is None:
        from superline.config import CONFIG

        args.db = Path(CONFIG.db_path)
    if not args.db.is_file():
        parser.error(f"no database at {args.db}")
    uploads = args.uploads or args.db.parent / "uploads"
    conn = _connect(args.db)
    if args.dry_run:
        found = purge.plan(conn, args.patient)
    else:
        conn.execute("BEGIN IMMEDIATE")
        try:
            found = purge.purge(conn, args.patient, uploads_dir=uploads)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    width = max((len(table) for table in found["tables"]), default=5)
    for table, count in sorted(found["tables"].items()):
        print(f"{table:<{width}}  {count}")
    total = sum(found["tables"].values())
    verb = "would delete" if args.dry_run else "deleted"
    print(f"{verb} {total} rows for {args.patient}; upload files: {len(found['uploads'])}")
    if args.platform_memory:
        if args.dry_run:
            print("platform memory subject: would delete")
        else:
            try:
                print("platform memory subject:", asyncio.run(_delete_platform_subject(args.patient)))
            except Exception as exc:  # report the class only: an SDK error can echo a credential
                print(f"platform memory subject: not deleted ({type(exc).__name__})")
                return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
