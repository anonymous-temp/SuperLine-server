"""Operator CLI for importing, refreshing, and inspecting trial maintenance."""
import argparse
import asyncio
import json
from pathlib import Path

from . import Store
from .refresh import execute


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    importer = commands.add_parser("import")
    importer.add_argument("--file", type=Path, help="optional additional v2 registry export")
    for name in ("refresh", "translate", "assess"):
        commands.add_parser(name).add_argument("--visible-only", action="store_true", help="enrich A and B trials only")
    commands.add_parser("status")
    args = parser.parse_args()
    if args.operation == "status":
        store = Store()
        result = {"ct_watermark": store.watermark(), "runs": store.status()}
    else:
        result = asyncio.run(execute(args.operation, path=getattr(args, "file", None),
                                     scope="visible" if getattr(args, "visible_only", False) else "all"))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(bool(result.get("failed") or result.get("skipped")))


if __name__ == "__main__":
    raise SystemExit(main())
