"""Scripted walk of the real app on the lab phone: the same messages every time, no simulated person and no judge.

    python3 walk.py --run runs/walk-1205 --journeys walks.json [--only id,id] [--keep]

Each journey starts on a fresh account (`dev.sh fresh`), types its messages one by one, waits for each answer and for any
task it started (the same wait as sim.py), and keeps the replies, the tasks, a screenshot per turn and what the server
recorded for the account (`lab/evidence.py`). The account is deleted at the end unless --keep (to look at its pages).
Reading the result is a person's job: this script only records.
"""
import argparse
import json
import re
import time
from pathlib import Path

import sim

HERE = Path(__file__).resolve().parent


def walk(journey, out_dir, keep):
    record = {"id": journey["id"], "title": journey["title"], "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
              "app": sim.dev("version"), "turns": []}
    sim.dev("delete")  # an account left by an interrupted walk
    for attempt in range(30):
        if sim.dev("fresh", timeout=120) == "ready":
            break
        time.sleep(180)  # the enrolment limit per address and clock hour: wait for the next window
    else:
        raise RuntimeError("the app did not reach a fresh chat")
    digest = sim.dev("digest")
    state = sim.store()
    known = {m["id"] for m in state["messages"]}
    record["greeting"] = [m["text"] for m in state["messages"] if m["role"] == "assistant"]
    for number, text in enumerate(journey["say"], 1):
        text = re.sub(r"\s+", " ", text).strip()
        started = time.time()
        sim.send(text)
        got = sim.wait_turn(text, known, started)
        state = got["state"] or state
        known |= {m["id"] for m in state["messages"]}
        shot = f"/root/superline/simeval/shots/{out_dir.name}-{journey['id']}-{number:02d}.jpg"
        try:
            sim.dev("shot", shot)
        except Exception:  # noqa: BLE001 - a missing screenshot does not stop the walk
            shot = None
        turn = {"n": number, "say": text, "ok": got["ok"], "first_reply_s": got["first_reply_s"],
                "total_s": got["total_s"], "shot": shot,
                "replies": [{"text": r.get("text"), "task": bool(r.get("taskId")), "error": bool(r.get("error"))}
                            for r in got["replies"]],
                "tasks": [{k: t.get(k) for k in ("title", "status", "cloudErrand", "result", "detail", "goal")}
                          for t in got["tasks"]]}
        record["turns"].append(turn)
        print(f"{journey['id']} {number:02d} ok={got['ok']} first={got['first_reply_s']} total={got['total_s']} "
              f"tasks={[t['status'] for t in got['tasks']]}", flush=True)
        (out_dir / f"{journey['id']}.json").write_text(json.dumps(record, ensure_ascii=False, indent=1))
    record["evidence"] = json.loads(sim.ssh(sim.APP_HOST, f"{sim.EVIDENCE} {digest}"))
    record["store_tasks"] = [{k: t.get(k) for k in ("title", "status", "cloudErrand", "result", "detail", "goal")}
                             for t in state.get("tasks", [])]
    record["kept"] = keep
    if not keep:
        record["deleted"] = sim.dev("delete")
    record["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    (out_dir / f"{journey['id']}.json").write_text(json.dumps(record, ensure_ascii=False, indent=1))
    return record


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", required=True)
    parser.add_argument("--journeys", default=str(HERE / "walks.json"))
    parser.add_argument("--only", default="", help="comma-separated journey ids")
    parser.add_argument("--keep", action="store_true", help="keep the last journey's account (to look at its pages)")
    args = parser.parse_args()
    out_dir = Path(args.run)
    out_dir.mkdir(parents=True, exist_ok=True)
    journeys = json.loads(Path(args.journeys).read_text())
    if args.only:
        wanted = args.only.split(",")
        journeys = [j for j in journeys if j["id"] in wanted]
    for index, journey in enumerate(journeys):
        walk(journey, out_dir, keep=args.keep and index == len(journeys) - 1)


if __name__ == "__main__":
    main()
