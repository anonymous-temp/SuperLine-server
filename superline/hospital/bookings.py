"""Shared reservation and confirmation service for MCP and the hospital site."""
import json
import secrets
from collections import Counter
from datetime import date, timedelta

from .. import clock, db, ids, ledger
from ..appapi import activity, confirmations, store
from . import capacity

HOLD_MINUTES = 30


def init():
    db.connect().executescript("""
        CREATE TABLE IF NOT EXISTS hospital_reports (
            id TEXT PRIMARY KEY, patient TEXT NOT NULL, date TEXT NOT NULL, ready_at TEXT NOT NULL,
            data_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS hospital_sessions (
            token_hash TEXT PRIMARY KEY, patient TEXT NOT NULL, expires_wall REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS s1_booking_slots ON bookings(service,date,time,status);
        CREATE INDEX IF NOT EXISTS s1_patient_inbox ON inbox(patient,id);
    """)


def held(conn):
    return conn.execute("SELECT id,items_json FROM proposals WHERE status='held' AND expires_at>?", (clock.real.iso(),))


def reserved_slots(conn, day):
    reservations = Counter()
    for row in conn.execute("SELECT service,date,time,dept FROM bookings WHERE date=? AND status='booked'", (day,)):
        reservations[(row["service"], row["date"], row["time"], row["dept"] if row["service"] == "clinic" else None)] += 1
    for row in held(conn):
        reservations.update(capacity.slot_key(item) for item in json.loads(row["items_json"]) if item["date"] == day)
    return reservations


def make_item(service, day, time, doctor=None):
    spec = capacity.SERVICES[service]
    item = {"service": service, "label": spec["label"], "date": day, "time": time,
            "place": spec["place"], "prep": spec["prep"]}
    if doctor:
        item.update(doctor=doctor, doctor_name=capacity.DOCTORS[doctor]["name"])
    return item


def slots(service, day, *, conn=None):
    conn = conn or db.connect()
    day = day.isoformat()
    taken = reserved_slots(conn, day)
    doctors = list(capacity.DOCTORS) if service == "clinic" else [None]
    result = []
    for time in capacity.SERVICES[service]["times"]:
        for doctor in doctors:
            item = make_item(service, day, time, doctor)
            left = capacity.available(item, taken[capacity.slot_key(item)])
            if left:
                result.append({**item, "remaining": left})
    return result


def proposal(patient, ref, *, conn=None):
    conn = conn or db.connect()
    row = conn.execute("SELECT * FROM proposals WHERE id=? AND patient=?", (ref, patient)).fetchone()
    if row is None:
        raise ledger.RuleError("not_found", "找不到这份预约单")
    status = row["status"]
    if status == "held" and row["expires_at"] <= clock.real.iso():
        status = "expired"
    items = json.loads(row["items_json"])
    return {"proposal_id": ref, "status": status, "items": items, "expires_at": row["expires_at"],
            "booking_ids": json.loads(row["booking_ids"] or "[]")}


def propose(patient, args):
    def operation(conn, effects):
        requested = args["items"]
        if not 1 <= len(requested) <= 6:
            raise ledger.RuleError("invalid_argument", "一次可保留 1 至 6 个时段")
        items, chosen = [], set()
        for req in requested:
            service, day, time = req["service"], req["date"], req["time"]
            if service not in capacity.SERVICES or time not in capacity.SERVICES[service]["times"]:
                raise ledger.RuleError("invalid_argument", "预约项目或时段有误")
            ledger.observed(day, allow_future=True)
            if (service, day, time) in chosen:
                raise ledger.RuleError("invalid_argument", "预约单里有重复时段")
            choices = [item for item in slots(service, date.fromisoformat(day), conn=conn) if item["time"] == time]
            if service == "clinic" and req.get("dept") not in (None, "", "泌尿外科", "泌尿外科门诊"):
                dept = req["dept"]
                choices = [item for item in choices if dept in (item["doctor"], item["doctor_name"])]
            if not choices:
                raise ledger.RuleError("invalid_argument", "这个时段无法预约，请另选时间")
            item = choices[0]
            item.pop("remaining")
            items.append(item)
            chosen.add((service, day, time))
        ref = ids.new_proposal()
        now = clock.real.now()
        expires = clock.real.iso(now + timedelta(minutes=HOLD_MINUTES))
        conn.execute("INSERT INTO proposals(id,patient,items_json,status,created_at,expires_at) VALUES (?,?,?,'held',?,?)",
                     (ref, patient, json.dumps(items, ensure_ascii=False), clock.real.iso(now), expires))
        data = {"proposal_id": ref, "items": items, "expires_at": expires,
                "total_on_site_min_est": capacity.simulate(items)["minutes_median"],
                "what_happens": "确认后预约生效，请按时到院。"}
        card = store.create_card(patient, "confirm.booking", "请确认预约", data, conn=conn)
        return {"data": data, "card": card, "say": "时段已保留，预约方案在确认卡上。"}

    result = ledger.write(patient, args["request_id"], "booking_propose", operation, arguments=args)
    activity.refresh(patient)
    return result


def submit(patient, args):
    def operation(conn, effects):
        ref = args["proposal_id"]
        confirmations.consume(patient, "proposal", ref, args.get("confirm_token"), conn=conn)
        draft = proposal(patient, ref, conn=conn)
        if draft["status"] != "held" or any(not capacity.available(item) for item in draft["items"]):
            raise ledger.RuleError("not_found", "这份预约单已失效，请重新选择时段")
        booking_ids = []
        for item in draft["items"]:
            booking_id = "LJ" + secrets.token_hex(6).upper()
            booking_ids.append(booking_id)
            dept = item.get("doctor") if item["service"] == "clinic" else item["label"]
            conn.execute("INSERT INTO bookings VALUES (?,?,?,?,?,?,'booked',?,?)",
                         (booking_id, patient, item["service"], dept, item["date"], item["time"], ref, clock.real.iso()))
            target = ({"target": {"type": "doctor", "id": item["doctor"]}} if "doctor" in item else {})
            ledger.store_batch(conn, effects, patient, {"x_booking": booking_id}, None, "booking", source_ref=booking_id,
                               event_data={"type": "booked", "dept": item["label"], "date": item["date"]},
                               event_extra=target)
        conn.execute("UPDATE proposals SET status='submitted',booking_ids=? WHERE id=?",
                     (json.dumps(booking_ids), ref))
        receipt = {
            "what": "临江医院预约已提交", "when": f"{draft['items'][0]['date']} {draft['items'][0]['time']}",
            "where": "临江医院", "booking_id": booking_ids[0], "booking_ids": booking_ids,
            "reminders": [item["prep"] for item in draft["items"]], "items": draft["items"],
        }
        card = store.create_card(patient, "receipt", "预约已提交", receipt, conn=conn)
        effects.append({"kind": "xiaoyin.task_done", "source": "app", "actor": {"type": "xiaoyin", "id": "xiaoyin"},
                        "target": {"type": "patient", "id": patient}, "data": {"task": "booking", "receipt_card": card},
                        "text": "小茵已提交临江医院预约。"})
        return {"data": {"proposal_id": ref, "booking_ids": booking_ids, "status": "submitted"},
                "card": card, "say": "预约已提交，请按时到院。"}

    result = ledger.write(patient, args["request_id"], "booking_submit", operation, arguments=args)
    activity.refresh(patient)
    return result


def list_bookings(patient, *, status=None):
    return [dict(row) for row in db.connect().execute(
        """SELECT * FROM bookings WHERE patient=? AND (? IS NULL OR status=?) ORDER BY date,time,id""",
        (patient, status, status),
    )]


def list_proposals(patient):
    rows = db.connect().execute(
        "SELECT id FROM proposals WHERE patient=? AND status='held' AND expires_at>? ORDER BY created_at,id",
        (patient, clock.real.iso()),
    ).fetchall()
    return [proposal(patient, row["id"]) for row in rows]


def next_injection(patient):
    if patient != ids.ZHOU:
        return None
    last = ledger.latest(patient, "x_injection")
    day = date.fromisoformat(last["observed_at"][:10]) if last else date(2026, 8, 27)
    return (day + timedelta(days=84)).isoformat()
