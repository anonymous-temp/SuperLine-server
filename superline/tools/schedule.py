"""Scheduling and time tools backed by the hospital and durable reminders."""
from datetime import date, datetime, timedelta

from .. import clock, db, ledger, profile, wm
from ..appapi.date_context import weekday
from ..hospital import bookings, capacity, care_team
from . import appointments
from .memory import local_habits


def _preferences(patient):
    """Every habit the patient asked superline to remember; the model decides which bear on this booking."""
    lines = (line.get("text", "") if isinstance(line, dict) else line for line in local_habits(patient))
    return [text for text in lines if isinstance(text, str) and text]


def _clinic_selection(patient, args, services):
    if any(capacity.is_clinic(service) for service in services):
        return care_team.select(patient, dept=args.get("dept"), doctor=args.get("doctor"))
    return None, None, []


async def constraints(patient, args):
    now = clock.real.now()
    when = date.fromisoformat(ledger.observed(args["date"], allow_future=True)[:10]) if "date" in args else now.date()
    services = dict.fromkeys(args.get("services") or capacity.SERVICES)
    department, doctor, choices = _clinic_selection(patient, args, services)
    hours, times, reasons = {}, {}, {}
    for service in services:
        spec = capacity.service_spec(service, department)
        if spec:
            is_clinic = capacity.is_clinic(service)
            reason = capacity.closed_reason(when, service, doctor if is_clinic else None, department=department)
            grid = [] if reason else list(spec["times"])
            slots = bookings.slots(service, when, department=department, doctor=doctor, now=now) if not reason else []
            details = {"label": spec["label"], "prep": spec["prep"], "place": spec["place"]}
            if is_clinic:
                details["department"] = capacity.DEPARTMENTS[department]["name"]
                if doctor:
                    details.update(doctor=doctor, doctor_name=capacity.DOCTORS[doctor]["name"])
        else:
            reason, grid, slots = care_team.CHOICE_MESSAGE, [], []
            details = {"clinic_choices": choices}
        reasons[service] = reason
        hours[service] = {**details, "opens": grid[0] if grid else None, "last_slot": grid[-1] if grid else None,
                          "times": grid, "open": reason is None, "closed_reason": reason}
        times[service] = list(dict.fromkeys(item["time"] for item in slots))
    open_day = any(reason is None for reason in reasons.values())
    next_injection = bookings.next_injection(patient, now=now)
    injection_plan = profile.value(patient, "injection") or {}
    name = weekday(when)
    data = {"date": when.isoformat(), "weekday": name, "services": hours, "open": open_day,
            "closed_reason": None if open_day else next(iter(reasons.values())),
            "available_times": times, "next_injection": next_injection["date"] if next_injection else None,
            "injection_cycle_days": injection_plan.get("every_days"),
            "fasting_hours": next((capacity.SERVICES[service]["fasting_hours"] for service in services
                                   if "fasting_hours" in capacity.SERVICES[service]), None),
            "preferences": _preferences(patient)}
    return {"data": data, "say": f"{data['date']} {name}。" + (care_team.CHOICE_MESSAGE if choices else "")}


def rollout(patient, args):
    when = date.fromisoformat(ledger.observed(args["date"], allow_future=True))
    services = args["services"]
    if not services:
        raise ledger.RuleError("invalid_argument", "请至少选择一项预约服务")
    department, doctor, choices = _clinic_selection(patient, args, services)
    if choices:
        return {"data": {"date": when.isoformat(), "routes": [], "clinic_choices": choices},
                "say": care_team.CHOICE_MESSAGE}
    now = clock.real.now()
    data = capacity.plans(when, services, lambda service, day: bookings.slots(
        service, day, department=department, doctor=doctor, now=now))
    closed = next((reason for service in services if (reason := capacity.closed_reason(
        when, service, doctor if capacity.is_clinic(service) else None, department=department))), None)
    say = "可以比较各条走法的在院时间和来回趟数。" if data["routes"] else closed or "这天排不开，换一天吧。"
    return {"data": data, "say": say}


REPEATS = {"daily": ("每天", 1), "weekly": ("每周", 7)}


def _reminder_time(args, now):
    """The moment a reminder is asked for: `in_minutes` from now, or `at` with a clock time."""
    if ("at" in args) == ("in_minutes" in args):
        raise ledger.RuleError("invalid_argument", "请提供具体提醒时间或几分钟后，两者任选一个")
    if "in_minutes" in args:
        minutes = args["in_minutes"]
        if type(minutes) is not int or not 1 <= minutes <= 1440:
            raise ledger.RuleError("invalid_argument", "提醒间隔应为 1 到 1440 分钟")
        return clock.real.iso(now + timedelta(minutes=minutes))
    parsed = ledger.observed(args["at"], allow_future=True)
    if len(parsed) == 10:
        raise ledger.RuleError("invalid_argument", "几点提醒你？")
    return clock.real.iso(datetime.fromisoformat(parsed))


def _reminder_row(row):
    data = {"id": row["id"], "at": row["at"], "text": row["text"]}
    if row["repeat_every"]:
        data["repeat"] = row["repeat_every"]
    return data


def _pending_reminders(conn, patient):
    return [_reminder_row(row) for row in conn.execute(
        "SELECT id,at,text,repeat_every FROM reminders WHERE patient=? AND fired_at IS NULL ORDER BY at,id LIMIT 30",
        (patient,))]


def _pending_reminder(conn, patient, reminder_id):
    if type(reminder_id) is not int:
        return None
    return conn.execute("SELECT id,at,text,repeat_every FROM reminders WHERE patient=? AND id=? AND fired_at IS NULL",
                        (patient, reminder_id)).fetchone()


def _which_reminder(patient):
    """No pending reminder has that id: nothing is changed, and the pending ones are handed back to pick from."""
    pending = _pending_reminders(db.connect(), patient)
    return {"data": {"status": "choose", "candidates": pending},
            "say": "没有找到这条提醒，什么都没有改。" if pending else "现在没有还没到点的提醒。"}


class _NoSuchReminder(Exception):
    pass


def reminder(patient, args):
    def operation(conn, effects):
        now = clock.real.now()
        when = _reminder_time(args, now)
        if not args["text"].strip():
            raise ledger.RuleError("invalid_argument", "要提醒你什么事？")
        repeat = args.get("repeat")
        # Natural-key guard: the same reminder (same time, same text once whitespace is ignored) is set only once,
        # even when the model retries with a new request id.
        norm = "".join(args["text"].split())
        for row in conn.execute(
            "SELECT id, at, text, created_at, repeat_every FROM reminders WHERE patient=? AND at=? AND fired_at IS NULL",
            (patient, when),
        ):
            if "".join(row["text"].split()) == norm:
                if repeat and row["repeat_every"] != repeat:
                    conn.execute("UPDATE reminders SET repeat_every=? WHERE id=?", (repeat, row["id"]))
                    return {"data": {"id": row["id"], "at": row["at"], "text": row["text"], "repeat": repeat,
                                     "created_at": row["created_at"], "status": "repeat_set"},
                            "say": f"这个提醒已经有了，改成了{REPEATS[repeat][0]}重复。"}
                return {"data": {**_reminder_row(row), "created_at": row["created_at"], "status": "already_set"},
                        "say": "这个提醒已经设过了，不用再设。"}
        created_at = clock.real.iso(now)
        reminder_id = conn.execute(
            "INSERT INTO reminders(patient,at,text,created_at,repeat_every) VALUES (?,?,?,?,?)",
            (patient, when, args["text"], created_at, repeat),
        ).lastrowid
        data = {"id": reminder_id, "at": when, "text": args["text"], "created_at": created_at}
        if repeat:
            data["repeat"] = repeat
        return {"data": data, "say": f"提醒设好了，{REPEATS[repeat][0]}这个时间提醒。" if repeat else "提醒设好了。"}

    return ledger.write(patient, args["request_id"], "reminder_set", operation, arguments=args)


def reminder_change(patient, args):
    """Move, reword or re-pattern one pending reminder in place: it keeps its id, so no second reminder is left."""
    def operation(conn, effects):
        row = _pending_reminder(conn, patient, args.get("id"))
        if row is None:
            raise _NoSuchReminder
        timed = "at" in args or "in_minutes" in args
        text = args.get("text", row["text"])
        if not text.strip():
            raise ledger.RuleError("invalid_argument", "要提醒你什么事？")
        if not timed and "text" not in args and "repeat" not in args:
            raise ledger.RuleError("invalid_argument", "要改这条提醒的什么：时间、内容，还是重复方式？")
        when = _reminder_time(args, clock.real.now()) if timed else row["at"]
        repeat = {"none": None}.get(args["repeat"], args["repeat"]) if "repeat" in args else row["repeat_every"]
        conn.execute("UPDATE reminders SET at=?, text=?, repeat_every=? WHERE id=? AND patient=?",
                     (when, text, repeat, row["id"], patient))
        changed = conn.execute("SELECT id,at,text,repeat_every FROM reminders WHERE id=?", (row["id"],)).fetchone()
        return {"data": {**_reminder_row(changed), "status": "changed", "before": _reminder_row(row)},
                "say": "提醒改好了，原来那条不会再响。"}

    try:
        return ledger.write(patient, args["request_id"], "reminder_change", operation, arguments=args)
    except _NoSuchReminder:
        return _which_reminder(patient)


def reminder_cancel(patient, args):
    def operation(conn, effects):
        row = _pending_reminder(conn, patient, args.get("id"))
        if row is None:
            raise _NoSuchReminder
        conn.execute("UPDATE external_appointments SET reminder_id=NULL WHERE patient=? AND reminder_id=?", (patient, row["id"]))
        conn.execute("DELETE FROM reminders WHERE id=? AND patient=?", (row["id"], patient))
        return {"data": {**_reminder_row(row), "status": "cancelled"}, "say": "这条提醒取消了，不会再响。"}

    try:
        return ledger.write(patient, args["request_id"], "reminder_cancel", operation, arguments=args)
    except _NoSuchReminder:
        return _which_reminder(patient)


REMINDER_PAGE = 10


def today(patient, args):
    """Day facts and pending reminders. Reminders page by `reminder_cursor` (an offset) so the app's native
    scheduler can recover all of them; `next_reminder_cursor` is null on the last page."""
    try:
        offset = max(0, int(args.get("reminder_cursor") or 0))
    except (TypeError, ValueError):
        offset = 0
    rows = db.connect().execute(
        "SELECT id,at,text,repeat_every FROM reminders WHERE patient=? AND fired_at IS NULL ORDER BY at,id LIMIT ? OFFSET ?",
        (patient, REMINDER_PAGE + 1, offset)).fetchall()
    reminders, more = rows[:REMINDER_PAGE], len(rows) > REMINDER_PAGE
    now = clock.real.now()
    injection = bookings.next_injection(patient, now=now)
    simulated = bookings.list_bookings(patient, status="booked") if profile.simulated_hospital(patient) else []
    return {"data": {"date": now.date().isoformat(), "bookings": simulated,
                     "appointments": appointments.upcoming(patient, now.date()),
                     **({"next_injection": injection["date"] if injection else None}
                        if wm.care_plan(patient).get("next_injection") else {}),
                     "reminders": [_reminder_row(row) for row in reminders],
                     "next_reminder_cursor": offset + REMINDER_PAGE if more else None}}


HANDLERS = {"sched_constraints": constraints, "sched_rollout": rollout,
            "booking_propose": bookings.propose, "booking_submit": bookings.submit,
            "reminder_set": reminder, "reminder_change": reminder_change, "reminder_cancel": reminder_cancel,
            "appointment_record": appointments.record, "today": today}
