"""Shared reservation and confirmation service for MCP and the hospital site."""
import json
import secrets
from collections import Counter
from datetime import date, timedelta

from .. import clock, db, ids, ledger, profile
from ..appapi import activity, confirmations, store
from ..appapi.date_context import weekday
from . import capacity, care_team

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


def reserved_slots(conn, day, now):
    # Read both states in one snapshot so a concurrent submission is counted once.
    rows = conn.execute(
        """SELECT service, time, dept AS doctor
             FROM bookings JOIN patient_profile USING(patient)
            WHERE date=? AND status='booked' AND key='simulated_hospital' AND value_json='true'
           UNION ALL
           SELECT json_extract(item.value, '$.service'), json_extract(item.value, '$.time'),
                  json_extract(item.value, '$.doctor')
             FROM proposals JOIN patient_profile USING(patient), json_each(proposals.items_json) AS item
            WHERE patient_profile.key='simulated_hospital' AND value_json='true' AND status='held' AND expires_at>?
                AND json_extract(item.value, '$.date')=?""",
        (day, clock.real.iso(now), day),
    )
    return Counter((row["service"], day, row["time"], row["doctor"] if capacity.is_clinic(row["service"]) else None)
                   for row in rows)


def make_item(service, day, time, doctor=None):
    department = capacity.doctor_department(doctor)
    spec = capacity.service_spec(service, department)
    item = {"service": service, "label": spec["label"], "date": day, "time": time,
            "place": spec["place"], "prep": spec["prep"]}
    department = department or spec.get("department")
    if department:
        item.update(department=capacity.DEPARTMENTS[department]["name"], department_id=department)
    if doctor:
        item.update(doctor=doctor, doctor_name=capacity.DOCTORS[doctor]["name"])
    return item


def slots(service, day, *, department=None, doctor=None, conn=None, now=None):
    conn = conn or db.connect()
    now = now or clock.real.now()
    day = day.isoformat()
    taken = reserved_slots(conn, day, now)
    spec = capacity.service_spec(service, department)
    if not spec:
        return []
    doctors = capacity.clinic_doctors(department, doctor) if capacity.is_clinic(service) else [None]
    result = []
    for time in spec["times"]:
        for doctor in doctors:
            item = make_item(service, day, time, doctor)
            left = capacity.available(item, taken[capacity.slot_key(item)], now=now)
            if left:
                result.append({**item, "remaining": left})
    return result


def day_label(day, today):
    """How a day is written to the patient: 今天, 明天 or "11 月 26 日" (never an ISO date)."""
    if day == today:
        return "今天"
    if day == today + timedelta(days=1):
        return "明天"
    return f"{day.month} 月 {day.day} 日"


def slot_label(day, time, today):
    return f"{day_label(day, today)} {time}"


def _slot_error(service, day, time, department, doctor, options, *, conn, now):
    reason = capacity.closed_reason(day, service, doctor, department=department)
    half = capacity.half_day(time)
    if not reason:
        if day < now.date() or (day == now.date() and time <= now.strftime("%H:%M")):
            reason = "这个时间已经过了。"
        elif time not in capacity.service_spec(service, department)["times"]:
            reason = "这个时间约不了。"
        elif doctor and capacity.clinic_hours(day, doctor) != half:
            reason = "这位医生这个时间不出诊。"
        elif capacity.is_clinic(service) and not any(
                capacity.clinic_hours(day, key) == half for key in capacity.clinic_doctors(department)):
            name = capacity.DEPARTMENTS[department]["name"]
            reason = f"{weekday(day)}{'上午' if half == 'am' else '下午'}{name}不出诊，没有号。"
        else:
            reason = "这个时间约满了。"
    alternatives = []
    start = max(day, now.date())
    for offset in range(15):
        when = start + timedelta(days=offset)
        candidates = options if when == day else slots(service, when, department=department, doctor=doctor, conn=conn, now=now)
        if when == day and len(time) == 5 and time[2] == ":" and (time[:2] + time[3:]).isdigit():
            requested = int(time[:2]) * 60 + int(time[3:])
            candidates = sorted(candidates, key=lambda item: abs(capacity.minutes(item["time"]) - requested))
        for item in candidates:
            slot = {key: item[key] for key in ("date", "time")}
            if slot not in alternatives:
                alternatives.append(slot)
        if len(alternatives) >= 3:
            break
    alternatives = alternatives[:3]
    # Every alternative carries its date, also when it falls on the requested day.
    detail = "、".join(slot_label(date.fromisoformat(item["date"]), item["time"], now.date()) for item in alternatives)
    message = f"{day_label(day, now.date())}（{weekday(day)}）{time}，{reason}"
    message += f"最近能约的有：{detail}。" if detail else "两周内都约不上。"
    return ledger.RuleError("invalid_argument", message, closed_reason=reason, available_times=alternatives,
                            date=day.isoformat(), weekday=weekday(day))


def proposal(patient, ref, *, conn=None):
    conn = conn or db.connect()
    row = conn.execute("SELECT * FROM proposals WHERE id=? AND patient=?", (ref, patient)).fetchone()
    if row is None:
        raise ledger.RuleError("not_found", "这次的预约找不到了")
    status = row["status"]
    if status == "held" and row["expires_at"] <= clock.real.iso():
        status = "expired"
    items = json.loads(row["items_json"])
    for item in items:
        if "weekday" not in item:
            item["weekday"] = weekday(date.fromisoformat(item["date"]))
    return {"proposal_id": ref, "status": status, "items": items, "expires_at": row["expires_at"],
            "booking_ids": json.loads(row["booking_ids"] or "[]")}


def _booking_title(items, placed):
    label = "、".join(dict.fromkeys(capacity.SERVICES[item["service"]]["label"] for item in items))
    return f"约好了 · {label}" if placed else f"约{label} · 等你点同意"


def require_access(patient):
    if not profile.simulated_hospital(patient):
        raise ledger.RuleError("feature_unavailable",
                               "请在你就诊医院的 App 或小程序预约，约好后可以在这里记录。")


def propose(patient, args):
    require_access(patient)
    def operation(conn, effects):
        requested = args["items"]
        if not 1 <= len(requested) <= 6:
            raise ledger.RuleError("invalid_argument", "一次可保留 1 至 6 个时段")
        items, chosen = [], set()
        now = clock.real.now()
        for req in requested:
            service, day, time = req["service"], req["date"], req["time"]
            if service not in capacity.SERVICES:
                raise ledger.RuleError("invalid_argument", "预约项目或时段有误")
            when = date.fromisoformat(ledger.observed(day, allow_future=True)[:10])
            name = weekday(when)
            if (service, day, time) in chosen:
                raise ledger.RuleError("invalid_argument", f"{when.isoformat()} {name} 的预约时段有重复",
                                       date=when.isoformat(), weekday=name)
            department, doctor = None, None
            if capacity.is_clinic(service):
                department, doctor, clinics = care_team.select(patient, dept=req.get("dept"), doctor=req.get("doctor"))
                if not department:
                    raise ledger.RuleError("invalid_argument", care_team.CHOICE_MESSAGE, clinic_choices=clinics,
                                           date=when.isoformat(), weekday=name)
            options = slots(service, when, department=department, doctor=doctor, conn=conn, now=now)
            choices = [item for item in options if item["time"] == time]
            if not choices:
                raise _slot_error(service, when, time, department, doctor, options, conn=conn, now=now)
            item = choices[0]
            item.pop("remaining")
            item["weekday"] = name
            items.append(item)
            chosen.add((service, day, time))
        ref = ids.new_proposal()
        expires = clock.real.iso(now + timedelta(minutes=HOLD_MINUTES))
        conn.execute("INSERT INTO proposals(id,patient,items_json,status,created_at,expires_at) VALUES (?,?,?,'held',?,?)",
                     (ref, patient, json.dumps(items, ensure_ascii=False), clock.real.iso(now), expires))
        data = {"proposal_id": ref, "status": "awaiting_confirmation", "items": items, "expires_at": expires,
                "total_on_site_min_est": capacity.simulate(items)["minutes_median"],
                "what_happens": "点同意就约好了，记得按时去。"}
        card = store.create_card(patient, "confirm.booking", _booking_title(items, False), data, conn=conn)
        days = "、".join(dict.fromkeys(f"{item['date']} {item['weekday']}" for item in items))
        return {"data": data, "card": card, "say": f"{days} 的号先帮你留着，看下面卡片，点同意就约上。"}

    result = ledger.write(patient, args["request_id"], "booking_propose", operation, arguments=args)
    activity.refresh(patient)
    return result


def submit(patient, args):
    require_access(patient)
    def operation(conn, effects):
        ref = args["proposal_id"]
        confirmations.consume(patient, "proposal", ref, args.get("confirm_token"), conn=conn)
        draft = proposal(patient, ref, conn=conn)
        if draft["status"] != "held" or any(not capacity.available(item) for item in draft["items"]):
            raise ledger.RuleError("not_found", "这个号没了，重新挑个时间吧。")
        booking_ids = []
        for item in draft["items"]:
            booking_id = "LJ" + secrets.token_hex(6).upper()
            booking_ids.append(booking_id)
            dept = item.get("doctor") or item["label"]
            conn.execute("INSERT INTO bookings VALUES (?,?,?,?,?,?,'booked',?,?)",
                         (booking_id, patient, item["service"], dept, item["date"], item["time"], ref, clock.real.iso()))
            target = ({"target": {"type": "doctor", "id": item["doctor"]}} if "doctor" in item else {})
            ledger.store_batch(conn, effects, patient, {"x_booking": booking_id}, None, "booking", source_ref=booking_id,
                               event_data={"type": "booked", "dept": item.get("department", item["label"]), "date": item["date"]},
                               event_extra=target)
        conn.execute("UPDATE proposals SET status='submitted',booking_ids=? WHERE id=?",
                     (json.dumps(booking_ids), ref))
        receipt = {
            "what": f"{capacity.HOSPITAL_NAME}约好了", "when": f"{draft['items'][0]['date']} {draft['items'][0]['time']}",
            "where": capacity.HOSPITAL_NAME, "booking_id": booking_ids[0], "booking_ids": booking_ids,
            "reminders": [item["prep"] for item in draft["items"]], "items": draft["items"],
        }
        title = _booking_title(draft["items"], True)
        current = conn.execute("""SELECT id, data_json FROM cards
            WHERE patient=? AND type='confirm.booking' AND json_extract(data_json, '$.proposal_id')=?
            ORDER BY created_at DESC, id LIMIT 1""", (patient, ref)).fetchone()
        data = {**(json.loads(current["data_json"]) if current else {}), **receipt,
                "proposal_id": ref, "status": "submitted", "what_happens": "约好了，记得按时去。"}
        if current:
            card = current["id"]
            conn.execute("UPDATE cards SET title=?, data_json=? WHERE id=?",
                         (title, json.dumps(data, ensure_ascii=False), card))
        else:
            card = store.create_card(patient, "confirm.booking", title, data, conn=conn)
        effects.append({"kind": "xiaoyin.task_done", "source": "app", "actor": {"type": "xiaoyin", "id": "xiaoyin"},
                        "target": {"type": "patient", "id": patient}, "data": {"task": "booking", "receipt_card": card},
                        "text": f"SuperLine 已提交{capacity.HOSPITAL_NAME}预约。"})
        return {"data": {"proposal_id": ref, "booking_ids": booking_ids, "status": "submitted"},
                "card": card, "say": "约好了，记得按时去。"}

    result = ledger.write(patient, args["request_id"], "booking_submit", operation, arguments=args)
    activity.refresh(patient)
    return result


def booking_spec(row):
    service = row["service"]
    if service not in capacity.SERVICES:
        return {"label": service}
    return capacity.service_spec(service, capacity.doctor_department(row["dept"])) or capacity.SERVICES[service]


def booking_label(row):
    label = booking_spec(row)["label"]
    doctor = capacity.DOCTORS.get(row["dept"]) if capacity.is_clinic(row["service"]) else None
    return f"{label} · {doctor['name']}" if doctor else label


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


def next_injection(patient, *, now=None):
    """Return a confirmed appointment or the due date calculated from the last recorded injection."""
    now = now or clock.real.now()
    if profile.simulated_hospital(patient):
        booked = db.connect().execute(
            """SELECT date FROM bookings WHERE patient=? AND status='booked' AND service='inject' AND date>=?
                ORDER BY date,time,id LIMIT 1""", (patient, now.date().isoformat()),
        ).fetchone()
        if booked:
            return {"drug": None, "date": booked["date"], "source": "booking"}
    # The injection interval is the patient's own care-plan record (profile `injection`); without one, no due date.
    schedule = profile.value(patient, "injection")
    if not schedule:
        return None
    last = next(iter(ledger.facts(patient, "x_injection", until=clock.real.iso(now), limit=1)), None)
    if last is None:
        return None
    day = date.fromisoformat(last["observed_at"][:10])
    return {"drug": schedule.get("drug"), "date": (day + timedelta(days=schedule["every_days"])).isoformat(),
            "source": "injection_schedule", "last_date": ledger.display_observed(last)[:10],
            "every_days": schedule["every_days"]}


def injection_cycle_days(patient):
    schedule = profile.value(patient, "injection")
    return schedule["every_days"] if schedule else None
