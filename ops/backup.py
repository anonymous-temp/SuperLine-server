#!/usr/bin/env python3
"""Snapshot the live database with SQLite's online backup API, verify it and keep it gzip-compressed."""
import argparse
import gzip
import os
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path


def backup(database: Path, directory: Path, keep_days: int = 7):
    os.umask(0o077)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    now = datetime.now(UTC)
    target = directory / f"superline-{now:%Y%m%dT%H%M%SZ}.db"
    temporary = target.with_suffix(".partial")
    try:
        with (
            closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as source,
            closing(sqlite3.connect(temporary)) as destination,
        ):
            source.backup(destination, pages=512, sleep=0.1)
            if destination.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise RuntimeError("SQLite backup integrity check failed")
        # A snapshot is about a quarter of the database once compressed, so a week of them fits beside the live copy.
        packed = target.with_suffix(".db.gz.partial")
        with temporary.open("rb") as raw, gzip.open(packed, "wb", compresslevel=6) as out:
            shutil.copyfileobj(raw, out, 1 << 20)
        with packed.open("rb") as stream:
            os.fsync(stream.fileno())
        target = target.with_suffix(".db.gz")
        packed.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
        target.with_suffix(".db.gz.partial").unlink(missing_ok=True)
    cutoff = (now - timedelta(days=keep_days)).timestamp()
    for pattern in ("superline-????????T??????Z.db", "superline-????????T??????Z.db.gz"):
        for snapshot in directory.glob(pattern):
            if snapshot.stat().st_mtime < cutoff:
                snapshot.unlink()
    print(f"Backed up SQLite to {target.name} ({target.stat().st_size} bytes)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--keep-days", type=int, default=7, help="snapshots older than this are removed after a good backup")
    args = parser.parse_args()
    backup(args.database, args.directory, args.keep_days)
