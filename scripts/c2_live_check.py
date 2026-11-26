"""One-off live check of the frontier feed (C2): production platform (service account, <= 30 requests)
and DeepSeek (<= 5 items). Prints no secrets. Run once:  .venv/bin/python scripts/c2_live_check.py"""
import asyncio
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

SRC = Path("/home/coder/workspace/EviMedScience/.evimed-local/secrets")
tmp = Path(tempfile.mkdtemp(prefix="sl-c2-secrets-"))
tmp.chmod(stat.S_IRWXU)
(tmp / "platform-account.json").symlink_to(SRC / "superline-platform-account.json")
(tmp / "deepseek.key").symlink_to(SRC / "deepseek.api-key")
os.environ["SUPERLINE_SECRETS_DIR"] = str(tmp)
os.environ["SUPERLINE_HOME"] = tempfile.mkdtemp(prefix="sl-c2-home-")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from superline import clock, ledger  # noqa: E402
from superline.integrations import frontier  # noqa: E402
CHECK_PATIENT = __import__("os").environ.get("SUPERLINE_CHECK_PATIENT", "P400001")  # any patient id; none is built in


async def main():
    clock.init("2026-11-18T09:00:00+08:00")
    ledger.init()
    a = frontier.PlatformAdapter()
    P = CHECK_PATIENT
    try:
        items = await a.recent(None, 200)
    finally:
        reqs = a.request_count
        await a.aclose()
    frontier.upsert_items(items)
    prof = frontier.profile_for(P)
    scored = sorted(((frontier.score_item(i, prof, []), i) for i in items), key=lambda t: t[0]["score"], reverse=True)
    print(f"platform requests: {reqs}; items pulled (deduped): {len(items)}; relevant (score>=5): {sum(1 for s, _ in scored if s['relevant'])}")
    print("top 5 by deterministic relevance for the check patient:")
    for s, i in scored[:5]:
        print(f"  [{s['score']:.0f}] {i['title'][:70]} | {i['source']} | {s['topic']} | why: {'；'.join(s['reasons']) or '-'}")
    verdicts = []
    for s, i in scored[:5]:
        v = await frontier.llm_check(i, prof, [])
        verdicts.append(v)
        print(f"  llm check {i['item_id'][:12]}: yes={v['yes']} why={v['why']}")
    print("three-sentence rewrites of the top 2:")
    for s, i in scored[:2]:
        rw = await frontier.rewrite(i)
        print(f"  {i['title'][:50]} ->", rw["sentences"] if rw else f"REJECTED ({frontier.last_reject}); item would be skipped")
    print(f"model calls: {frontier.llm_call_count()}")


try:
    asyncio.run(main())
finally:
    shutil.rmtree(tmp, ignore_errors=True)
