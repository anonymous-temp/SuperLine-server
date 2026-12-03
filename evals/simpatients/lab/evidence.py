"""What the server recorded for one account, as JSON. Run on the application host as the service user:

    python3 evidence.py DIGEST        # DIGEST = sha256 of the app's token (`dev.sh digest`), the installations key

Read-only. Long text is clipped; nothing secret is read.
"""
import json
import sqlite3
import sys

DB = "/srv/superline/var/superline.db"


def rows(conn, sql, *args):
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def clip(value, limit):
    return value if not isinstance(value, str) or len(value) <= limit else value[:limit] + "…"


def main():
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    owner = conn.execute("SELECT owner FROM installations WHERE digest=?", (sys.argv[1],)).fetchone()
    if owner is None:
        print(json.dumps({"patient": None}))
        return
    patient = owner["owner"]
    # The column arrived with repeating reminders; an older database answers without it.
    repeat = ", repeat_every" if "repeat_every" in {r[1] for r in conn.execute("PRAGMA table_info(reminders)")} else ""
    out = {
        "patient": patient,
        "tools": rows(conn, "SELECT tool, ok, reason, sim_time FROM tool_calls WHERE patient=? ORDER BY id", patient),
        "errands": rows(conn, "SELECT id, title, goal, status, reason, created_at, finished_at, started_wall, "
                              "created_wall, result, handover_json FROM errands WHERE patient=? ORDER BY rowid", patient),
        "reminders": rows(conn, f"SELECT at, text, created_at, fired_at{repeat} FROM reminders WHERE patient=? ORDER BY id", patient),
        "facts": rows(conn, "SELECT point, value_json, observed_at, source_kind, status FROM facts WHERE patient=? "
                            "ORDER BY id DESC LIMIT 40", patient),
        "bookings": rows(conn, "SELECT service, dept, date, time, status FROM bookings WHERE patient=?", patient),
        "memory": rows(conn, "SELECT text, forgotten FROM memory_clauses WHERE patient=?", patient),
        "profile": rows(conn, "SELECT key, value_json, source FROM patient_profile WHERE patient=?", patient),
    }
    for errand in out["errands"]:
        errand["result"] = clip(errand["result"], 3000)
        errand["handover_json"] = clip(errand["handover_json"], 3000)
    for group in ("facts", "profile"):
        for row in out[group]:
            row["value_json"] = clip(row["value_json"], 300)
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
