#!/usr/bin/env python3
"""Snapshot the live database with SQLite's online backup API."""
import argparse
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path


def backup(database: Path, directory: Path):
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
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    cutoff = (now - timedelta(days=7)).timestamp()
    for snapshot in directory.glob("superline-????????T??????Z.db"):
        if snapshot.stat().st_mtime < cutoff:
            snapshot.unlink()
    print(f"Backed up SQLite to {target.name} ({target.stat().st_size} bytes)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    backup(args.database, args.directory)
