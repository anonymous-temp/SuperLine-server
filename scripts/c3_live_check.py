#!/usr/bin/env python3
"""ONE real per-criterion match on the production platform (C3 live check).

Uses the dedicated service account from $SUPERLINE_SECRETS_DIR/platform-account.json (never printed), a
synthetic case summary equivalent to the example patient's (built from the seed facts, no name), and one
ClinicalTrials.gov trial from data/trials.json. It takes 15-40 minutes and costs about CNY 2-3.

Safety: the job lives in a SQLite file under .lane/ so the script is resumable, and it refuses to start a
second match when a job for the same trial already exists (use --force-new only with the owner's say-so).

  SUPERLINE_SECRETS_DIR=/path/to/700-dir .venv/bin/python scripts/c3_live_check.py [--trial NCT04972669]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path
CHECK_PATIENT = __import__("os").environ.get("SUPERLINE_CHECK_PATIENT", "P400001")  # any patient id; none is built in

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
LANE = ROOT / ".lane"


def log(msg: str) -> None:
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    print(line, flush=True)
    with open(LANE / "c3_live.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trial", default="NCT04972669")
    ap.add_argument("--force-new", action="store_true")
    ap.add_argument("--retry-failed", action="store_true", help="re-open the failed job and continue from its saved phase (same platform run, no new match)")
    ap.add_argument("--poll", type=float, default=60)
    args = ap.parse_args()
    LANE.mkdir(exist_ok=True)
    if not os.environ.get("SUPERLINE_SECRETS_DIR"):
        print("set SUPERLINE_SECRETS_DIR to a 0700 directory holding platform-account.json (symlink is fine)")
        return 2
    os.environ.setdefault("SUPERLINE_HOME", str(LANE / "live-home"))

    from superline import clock, db, ledger
    from superline.integrations import matching as m
    from superline.integrations import trials_catalogue as cat
    from tests.c3_support import zhou_facts

    clock.init("2026-11-18T08:00:00+08:00")
    rows = zhou_facts()
    ledger.facts = lambda patient, point=None, **k: [f for f in rows if point in (None, f["point"])]     # seed facts, as the ledger would hold them
    trial = cat.get(args.trial)
    if trial is None or trial["registry"] != "clinicaltrials.gov":
        print("choose a ClinicalTrials.gov trial from data/trials.json")
        return 2

    store = m.JobStore(db.connect(LANE / "c3_live.db"))
    sink = {}

    def keep(report):
        sink["raw"] = report
        (LANE / "c3_live_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")

    client = m.PlatformClient(m._creds_from_secret)
    ad = m.PlatformAdapter(client=client, store=store, poll_s=args.poll, on_report=keep)
    existing = store.for_patient(CHECK_PATIENT, args.trial)
    if args.retry_failed and existing and existing[0]["status"] == "failed":
        store.update(existing[0]["job_id"], status="running")
        existing = store.for_patient(CHECK_PATIENT, args.trial)
        log(f"re-opened failed job {existing[0]['job_id']} at phase {existing[0]['phase']}")
    open_ = [j for j in existing if j["status"] in ("queued", "running")]
    if open_:
        jid = open_[0]["job_id"]
        log(f"resuming job {jid} (phase {open_[0]['phase']})")
        await ad.resume()
    elif existing and not args.force_new:
        jid = existing[0]["job_id"]
        log(f"job {jid} already {existing[0]['status']}; not starting a second match")
    else:
        summary = cat.patient_summary(CHECK_PATIENT)
        assert "周" not in summary and len(summary) <= 2000
        r = await ad.start(summary, trial, patient=CHECK_PATIENT)
        jid = r["job_id"]
        log(f"started job {jid} for {args.trial}; summary {len(summary)} chars")

    last = None
    while True:
        j = store.get(jid)
        key = (j["status"], j["phase"], json.dumps(j["progress"].get("statuses"), sort_keys=True), j["progress"].get("plugin_state"))
        if key != last:
            last = key
            log(f"status={j['status']} phase={j['phase']} round={j['round']} runs={j['progress'].get('statuses')} plugin={j['progress'].get('plugin_state')}")
        if j["status"] in ("done", "failed"):
            break
        try:
            await ad.service.wait_idle(args.poll)
        except asyncio.TimeoutError:
            pass
    res = await ad.result(jid)
    log("---- RESULT ----")
    if res["status"] == "failed":
        log("FAILED at step %s (code %s): %s" % (res["error"].get("where"), res["error"].get("code"), res["error"].get("message")))
        log("platform call log (method path status request-id): " + "; ".join(client.log[-12:]))
        return 1
    c = res["counts"]
    log(f"verdict={res['verdict']} rounds={res.get('rounds')} met={c['met']} not_met={c['not_met']} uncertain={c['uncertain']} "
        f"not_applicable={c['not_applicable']} total={c['total']}")
    shown, seen = [], set()
    for want in ("met", "not_met", "uncertain"):
        for cr in res["criteria"]:
            if cr["verdict"] == want and want not in seen:
                shown.append(cr)
                seen.add(want)
    for cr in shown:
        log(f"[{cr['kind']}] {cr['verdict']} | {cr['text'][:110]} | reason: {cr['evidence'][:160]} | needs: {cr.get('needs')}")
    log("open questions: " + "; ".join(map(str, res.get("open_questions") or [])))
    log("DONE")
    await client.aclose()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
