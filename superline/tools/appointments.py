"""Appointments already made with the patient's own provider."""
from datetime import datetime, timedelta

from .. import clock, db, ledger


def upcoming(patient, day):
    return [dict(row) for row in db.connect().execute(
        """SELECT id,date,time,place,department,doctor,purpose,reminder_id FROM external_appointments
           WHERE patient=? AND date>=? ORDER BY date,time,id""", (patient, day.isoformat()),
    )]


def record(patient, args):
    def operation(conn, effects):
        day, time = args["date"], args["time"]
        stamp = ledger.observed(f"{day}T{time}:00+08:00", allow_future=True)
        starts = datetime.fromisoformat(stamp)
        place, department, doctor, purpose = (
            args.get(field, "").strip() for field in ("place", "department", "doctor", "purpose")
        )
        if not place or not purpose:
            raise ledger.RuleError("invalid_argument", "请填写预约地点和目的。")
        fields = (patient, day, time, place, department, doctor, purpose)
        existing = conn.execute(
            """SELECT a.id,a.reminder_id,r.at AS reminder_at FROM external_appointments a
               JOIN reminders r ON a.reminder_id=r.id AND a.patient=r.patient
               WHERE a.patient=? AND a.date=? AND a.time=? AND a.place=? AND a.department=? AND a.doctor=? AND a.purpose=?""",
            fields,
        ).fetchone()
        details = {"date": day, "time": time, "place": place, "department": department or None,
                   "doctor": doctor or None, "purpose": purpose}
        if existing is not None:
            return {"data": {**details, **dict(existing), "status": "already_recorded"},
                    "say": "这个预约已经记录并设过提醒。"}
        now = clock.real.now()
        if starts <= now:
            raise ledger.RuleError("invalid_argument", "请填写尚未开始的预约时间。")
        if "reminder_at" in args:
            target = ledger.observed(args["reminder_at"], allow_future=True)
            if len(target) == 10 or not now < datetime.fromisoformat(target) < starts:
                raise ledger.RuleError("invalid_argument", "提醒时间应在现在之后、预约开始前。")
        else:
            target = clock.real.iso(max(now, starts - timedelta(hours=1)))
        location = " ".join(value for value in (place, department, doctor) if value)
        note = f"{day} {time} · {location} · {purpose}"
        reminder_id = conn.execute(
            "INSERT INTO reminders(patient,at,text,created_at) VALUES (?,?,?,?)",
            (patient, target, note, clock.real.iso(now)),
        ).lastrowid
        appointment_id = conn.execute(
            """INSERT INTO external_appointments(patient,date,time,place,department,doctor,purpose,reminder_id)
               VALUES (?,?,?,?,?,?,?,?)""", (*fields, reminder_id),
        ).lastrowid
        return {"data": {**details, "id": appointment_id, "reminder_id": reminder_id, "reminder_at": target,
                         "status": "recorded"}, "say": "预约记下了，提醒也设好了。"}

    return ledger.write(patient, args["request_id"], "appointment_record", operation, arguments=args)
