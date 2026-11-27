"""Live check of the C1 platform adapter against production, with a throwaway subject.

Run with SUPERLINE_SECRETS_DIR pointing at a 0700 directory holding symlinks to memory.key and
platform-account.json. Prints no secrets. The subject is deleted at the end, even on failure.
"""
import asyncio
import os
import secrets
import sys
import tempfile
import time

os.environ["SUPERLINE_HOME"] = tempfile.mkdtemp(prefix="sl-c1-live-")      # throwaway memory_sources db
os.environ["SUPERLINE_MEMORY"] = "platform"

import httpx  # noqa: E402

from superline.config import CONFIG  # noqa: E402
from superline.integrations import memory as M  # noqa: E402
CHECK_PATIENT = __import__("os").environ.get("SUPERLINE_CHECK_PATIENT", "P400001")  # any patient id; none is built in

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""), flush=True)


def flat(groups):
    return [ln for v in groups.values() for ln in v]


async def wait_for(label, fn, timeout=420, every=10):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = await fn()
        if v:
            print(f"      ({label}: {int(time.time() - t0)}s)", flush=True)
            return v
        await asyncio.sleep(every)
    return None


async def main() -> int:
    subject = "SLTEST-C1-" + secrets.token_hex(3)
    a = M.PlatformAdapter()
    print(f"subject {subject}")
    try:
        # read-only: the real patient exists
        base = a._ensure_client().base_url
        r = await a._ensure_client().get("/records", params={"pageSize": 5},
                                         headers={"Authorization": f"Bearer {a._key}", "X-Subject": CHECK_PATIENT})
        check("configured subject GET /records is 200", r.status_code == 200, f"status {r.status_code}")

        r1 = await a.remember(subject, "他习惯早上六点起床", "habit", "我习惯早上六点起床，起来先喝一杯温水。",
                              request_id="live-check-1", said_at="2026-11-17T06:10:00+08:00")
        r2 = await a.remember(subject, "他打算下周三去临江医院复查", "doing", "我打算下周三去临江医院复查。",
                              request_id="live-check-2", said_at="2026-11-18T08:20:00+08:00")
        check("remember x2 accepted (pending)", r1["pending"] and r2["pending"], f"{r1['state']}/{r2['state']}")
        m1, m2 = r1["message_id"], r2["message_id"]

        async def both_written():
            lines = flat((await a.list(subject))["groups"])
            have = {ln["message_id"] for ln in lines}
            return lines if {m1, m2} <= have else None

        lines = await wait_for("both lines written", both_written)
        check("both lines completed", lines is not None)
        if not lines:
            return 1
        by_mid = {}
        for ln in lines:
            by_mid.setdefault(ln["message_id"], []).append(ln)
        l1, l2 = by_mid[m1][0], by_mid[m2][0]
        check("list shows day + original sentence",
              l1["source"]["date"] == "2026-11-17" and l1["source"]["text"].startswith("我习惯早上六点")
              and l2["source"]["date"] == "2026-11-18" and l2["source"]["text"].startswith("我打算下周三"),
              f"{l1['source']['date']} / {l2['source']['date']}")
        check("categories follow what was said", l1["category"] == "habit" and l2["category"] == "doing",
              f"{l1['category']}/{l2['category']}")

        # recall is lexical and its index lags the records by roughly 30 s: poll
        async def recalled():
            got = await a.recall(subject, "起床", limit=5)
            return got if any("起床" in i["text"] for i in got) else None

        items = await wait_for("recall index caught up", recalled, timeout=120, every=10)
        check("recall finds the wake-up line", items is not None, f"{len(items or [])} items")

        out = await a.forget(subject, l1["line_id"], None)
        after = await a.list(subject)
        check("forget by id: gone from list, present in forgotten",
              l1["line_id"] not in {x["line_id"] for x in flat(after["groups"])}
              and l1["line_id"] in {x["line_id"] for x in after["forgotten"]} and out["restorable"])

        await a.restore(subject, l1["line_id"])
        back = await a.list(subject)
        check("restore: back in list, gone from forgotten",
              l1["line_id"] in {x["line_id"] for x in flat(back["groups"])}
              and l1["line_id"] not in {x["line_id"] for x in back["forgotten"]})

        ov = await a.overview(subject)
        check("overview counts", ov["total"] >= 2, str(ov["counts"]))

        before = len(flat((await a.list(subject))["groups"]))
        turn = await a.submit_turn(subject, [
            {"role": "user", "text": "我老伴不让我吃太咸，我平时口味清淡。", "ts": "2026-11-18T09:00:00+08:00"},
            {"role": "assistant", "text": "好的，我会提醒清淡饮食。", "ts": "2026-11-18T09:00:05+08:00"}])
        check("submit_turn: episode accepted and confirmed", turn.get("accepted") is True,
              f"state={turn.get('state')} kept={turn.get('kept')}")

        async def turn_done():
            st = await a.turn_state(subject, turn["job_id"], turn.get("revision"))
            return st if st == "completed" else None

        try:
            st = await wait_for("turn admission completed", turn_done, timeout=300)
        except M.MemoryRejected as e:
            st = None
            print(f"      (re-confirm rejected: {e.code})")
        check("turn admission completes", st == "completed", str(st))
        print(f"      lines before/after turn: {before} -> {len(flat((await a.list(subject))['groups']))}")
    except Exception as e:  # report, then clean up
        check("unexpected error", False, f"{type(e).__name__}: {str(e)[:200]}")
    finally:
        try:
            c = a._ensure_client()
            d = await c.delete("/subject", headers={"Authorization": f"Bearer {a._key}", "X-Subject": subject})
            check("DELETE subject", d.status_code == 200 and d.json()["data"]["deleted"] is True, f"status {d.status_code}")
        except Exception as e:
            check("DELETE subject", False, type(e).__name__)
        await a.aclose()
    bad = [n for n, ok, _ in RESULTS if not ok]
    print("RESULT:", "all passed" if not bad else f"FAILED: {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
