"""Durable cards and inbox messages shared with adjacent work packages."""
import json
from datetime import datetime, timedelta

from .. import clock, db, ids
from ..medical.patient_copy import display_value, plain_text

MESSAGE_FIELDS = "id, kind, speak, prompt_hint, card, priority, created_at, reminder_id"


def create_card(patient, type, title, data, *, conn=None, at=None):
    conn = conn or db.connect()
    card_id = ids.new_card()
    conn.execute("INSERT INTO cards VALUES(?,?,?,?,?,?)",
                 (card_id, patient, type, title, json.dumps(data, ensure_ascii=False), at or clock.real.iso()))
    return card_id


def get_card(patient, card_id):
    row = db.connect().execute("SELECT id, type, title, data_json, created_at FROM cards WHERE id=? AND patient=?",
                               (card_id, patient)).fetchone()
    if row is None:
        return None
    title = plain_text(row["title"] or "")
    data = json.loads(row["data_json"])
    if row["type"] == "lab.diff":
        from .. import lab_flags
        from .lab_items import split_reference, split_value

        for item in data["items"]:
            if "flag_source" in item:
                continue
            value, _, _ = split_value(str(item.get("value", "")))
            reference, _ = split_reference(item.get("reference") or "")
            item.update(lab_flags.flag(value, reference, report_flag=item.get("report_flag", item.get("flag"))))
        if "abnormal" in data:
            data["abnormal"] = [item["name"] for item in data["items"]
                                if item.get("flag") and item.get("flag_source") == "reference_range"]
    data = display_value(data)
    if row["type"] == "chart.recovery":
        title = "病程推演"
        data["note"] = title
    return {"card_id": row["id"], "type": row["type"], "title": title, "created_at": row["created_at"], "data": data}


def _inbox_id(conn):
    return conn.execute(
        """INSERT INTO meta(key,value) VALUES ('s1_inbox_hwm', (SELECT coalesce(max(id),0)+1 FROM inbox))
           ON CONFLICT(key) DO UPDATE SET value=max(CAST(meta.value AS INTEGER)+1, CAST(excluded.value AS INTEGER))
           RETURNING CAST(value AS INTEGER)""",
    ).fetchone()[0]


def enqueue(patient, kind, speak, prompt_hint, *, card=None, priority="normal", due_at=None, conn=None, reminder_id=None):
    if conn is None:
        with db.tx() as tx:
            return enqueue(patient, kind, speak, prompt_hint, card=card, priority=priority, due_at=due_at, conn=tx,
                           reminder_id=reminder_id)
    message_id = _inbox_id(conn)
    now = clock.real.iso()
    due_at = due_at or now
    conn.execute(
        """INSERT INTO inbox(id,patient,kind,speak,prompt_hint,card,priority,due_at,created_at,reminder_id)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (message_id, patient, kind, speak[:120], prompt_hint[:600], card, priority, due_at,
         due_at if due_at <= now else None, reminder_id),
    )
    return message_id


def activate_due(conn, now):
    for row in conn.execute("SELECT * FROM reminders WHERE fired_at IS NULL AND at<=? ORDER BY at,id", (now,)).fetchall():
        if row["at"][:10] < now[:10]:
            when = row["at"][:16].replace("T", " ")
            enqueue(row["patient"], "reminder", f"{when} 的提醒晚到了：{row['text']}",
                    f"这条提醒已错过，请告知原定时间。提醒原文：{row['text']}", priority="low", due_at=now, conn=conn,
                    reminder_id=row["id"])
        else:
            enqueue(row["patient"], "reminder", row["text"], "用“你”直接提醒这件已设置的事。", due_at=row["at"], conn=conn,
                    reminder_id=row["id"])
        conn.execute("UPDATE reminders SET fired_at=? WHERE id=?", (now, row["id"]))
        days = {"daily": 1, "weekly": 7}.get(row["repeat_every"])
        if days:
            # The next occurrence is the first one still ahead, so a server that was down does not replay each missed day.
            following, moment = datetime.fromisoformat(row["at"]), datetime.fromisoformat(now)
            while following <= moment:
                following += timedelta(days=days)
            conn.execute("INSERT INTO reminders(patient,at,text,created_at,repeat_every) VALUES (?,?,?,?,?)",
                         (row["patient"], clock.real.iso(following), row["text"], now, row["repeat_every"]))
    pending = conn.execute(
        "SELECT id,patient FROM inbox WHERE created_at IS NULL AND due_at<=? ORDER BY due_at,id", (now,),
    ).fetchall()
    for row in pending:
        newer = conn.execute("SELECT 1 FROM inbox WHERE patient=? AND id>? AND created_at IS NOT NULL LIMIT 1",
                             (row["patient"], row["id"])).fetchone()
        message_id = _inbox_id(conn) if newer else row["id"]
        conn.execute("UPDATE inbox SET id=?,created_at=due_at WHERE id=?", (message_id, row["id"]))


def inbox(patient, since):
    with db.tx() as conn:
        rows = conn.execute(
            f"""SELECT {MESSAGE_FIELDS} FROM inbox AS message
                WHERE patient=? AND id>? AND created_at IS NOT NULL ORDER BY id LIMIT 100""",
            (patient, since),
        ).fetchall()
        if rows:
            conn.executemany("UPDATE inbox SET delivered_at=coalesce(delivered_at, ?) WHERE id=?",
                             ((clock.real.iso(), row["id"]) for row in rows))
    # The native app reconciles reminders by their server id; other kinds carry no reminder_id.
    return [{key: plain_text(value) if key == "speak" else value
             for key, value in dict(row).items() if key != "reminder_id" or value is not None} for row in rows]
