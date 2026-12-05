"""P0: banned product words (docs/contracts/00-names.md) appear nowhere in the repository."""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BANNED = re.compile(r"(?<![青胰])岛|小满|演示|island|Island|ISLAND|mingri|Mingri")
SKIP_DIRS = {".git", ".venv", "node_modules", "var", "__pycache__", ".pytest_cache", ".lane"}
SKIP_PREFIX = ("web/vendor/", "ops/")  # ops/ holds lab scripts that must name the real legacy container and paths


def files():
    for p in ROOT.rglob("*"):
        if p.is_dir() or any(part in SKIP_DIRS for part in p.parts):
            continue
        rel = p.relative_to(ROOT).as_posix()
        if rel.startswith(SKIP_PREFIX) or rel in ("tests/test_names.py", "docs/contracts/00-names.md", "docs/LESSONS.md"):
            continue
        yield p, rel


def test_no_banned_words_in_paths_or_text():
    hits = []
    for p, rel in files():
        if BANNED.search(rel):
            hits.append(rel)
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if BANNED.search(line):
                hits.append(f"{rel}:{i}: {line.strip()[:80]}")
    assert not hits, "\n".join(hits[:40])
