"""Give the cloud phone one step at a time and report how each went: the executor side on its own, no person app.

A throwaway account is enrolled against BASE (its token lives in this process only), each goal is posted to
`/app/v1/errands` exactly as a person's app would, the step is followed to its end, and the account is deleted.

    python3 cloudstep.py BASE "goal one" "goal two" …        # BASE e.g. http://127.0.0.1:8791 on the application host

Prints one JSON line per step: status, seconds, the executor's step titles, the result text and the handover.
Used to check a change to the step brief, or what the cloud phone can do once apps are signed in, without spending a
whole conversation on it.
"""
import json
import secrets
import ssl
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/")
TOKEN = "sl2." + secrets.token_hex(32)
CONTEXT = ssl.create_default_context()


def call(method, path, body=None, timeout=40):
    request = urllib.request.Request(BASE + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
                                              "X-SuperLine-Build": "109"})
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=CONTEXT if BASE.startswith("https") else None) as reply:
            return reply.status, json.loads(reply.read() or b"{}")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


def main():
    status, body = call("POST", "/app/v1/enroll", {})
    if status not in (200, 201):
        print(json.dumps({"enroll": status, "body": body}, ensure_ascii=False))
        return 1
    try:
        for goal in sys.argv[2:]:
            began = time.time()
            status, body = call("POST", "/app/v1/errands", {"request_id": "bench-" + secrets.token_hex(8), "goal": goal,
                                                            "title": goal[:16]})
            if status not in (200, 201):
                print(json.dumps({"goal": goal, "refused": status, "body": body}, ensure_ascii=False), flush=True)
                continue
            errand = body["errand"]
            while errand["status"] in ("queued", "assigned", "running") and time.time() - began < 900:
                status, body = call("GET", f"/app/v1/errands/{errand['id']}?wait=20&status={errand['status']}", timeout=60)
                errand = body.get("errand", errand) if status == 200 else errand
                if status != 200:
                    time.sleep(5)
            print(json.dumps({
                "goal": goal, "status": errand["status"], "reason": errand.get("reason"), "seconds": round(time.time() - began),
                "steps": [event["title"] for event in errand.get("events", [])],
                "result": errand.get("result"), "handover": errand.get("handover"),
            }, ensure_ascii=False), flush=True)
    finally:
        status, _ = call("POST", "/app/v1/account/delete", {"confirm": True})
        print(json.dumps({"account_deleted": status}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
