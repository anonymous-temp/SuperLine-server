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


def reminder(patient, args):
    def operation(conn, effects):
        if ("at" in args) == ("in_minutes" in args):
            raise ledger.RuleError("invalid_argument", "请提供具体提醒时间或几分钟后，两者任选一个")
        now = clock.real.now()
        if "in_minutes" in args:
            minutes = args["in_minutes"]
            if type(minutes) is not int or not 1 <= minutes <= 1440:
                raise ledger.RuleError("invalid_argument", "提醒间隔应为 1 到 1440 分钟")
            target = now + timedelta(minutes=minutes)
        else:
            parsed = ledger.observed(args["at"], allow_future=True)
            if len(parsed) == 10:
                raise ledger.RuleError("invalid_argument", "几点提醒你？")
            target = datetime.fromisoformat(parsed)
        if not args["text"].strip():
            raise ledger.RuleError("invalid_argument", "要提醒你什么事？")
        when = clock.real.iso(target)
        # Natural-key guard: the same reminder (same time, same text once whitespace is ignored) is set only once,
        # even when the model retries with a new request id.
        norm = "".join(args["text"].split())
        for row in conn.execute(
            "SELECT id, at, text, created_at FROM reminders WHERE patient=? AND at=? AND fired_at IS NULL",
            (patient, when),
        ):
            if "".join(row["text"].split()) == norm:
                return {"data": {**dict(row), "status": "already_set"},
                        "say": "这个提醒已经设过了，不用再设。"}
        created_at = clock.real.iso(now)
        reminder_id = conn.execute(
            "INSERT INTO reminders(patient,at,text,created_at) VALUES (?,?,?,?)",
            (patient, when, args["text"], created_at),
        ).lastrowid
        return {"data": {"id": reminder_id, "at": when, "text": args["text"], "created_at": created_at},
                "say": "提醒设好了。"}

    return ledger.write(patient, args["request_id"], "reminder_set", operation, arguments=args)


REMINDER_PAGE = 10


def today(patient, args):
    """Day facts and pending reminders. Reminders page by `reminder_cursor` (an offset) so the app's native
    scheduler can recover all of them; `next_reminder_cursor` is null on the last page."""
    try:
        offset = max(0, int(args.get("reminder_cursor") or 0))
    except (TypeError, ValueError):
        offset = 0
    rows = db.connect().execute(
        "SELECT id,at,text FROM reminders WHERE patient=? AND fired_at IS NULL ORDER BY at,id LIMIT ? OFFSET ?",
        (patient, REMINDER_PAGE + 1, offset)).fetchall()
    reminders, more = rows[:REMINDER_PAGE], len(rows) > REMINDER_PAGE
    now = clock.real.now()
    injection = bookings.next_injection(patient, now=now)
    simulated = bookings.list_bookings(patient, status="booked") if profile.simulated_hospital(patient) else []
    return {"data": {"date": now.date().isoformat(), "bookings": simulated,
                     "appointments": appointments.upcoming(patient, now.date()),
                     **({"next_injection": injection["date"] if injection else None}
                        if wm.care_plan(patient).get("next_injection") else {}),
                     "reminders": [dict(row) for row in reminders],
                     "next_reminder_cursor": offset + REMINDER_PAGE if more else None}}


HANDLERS = {"sched_constraints": constraints, "sched_rollout": rollout,
            "booking_propose": bookings.propose, "booking_submit": bookings.submit,
            "reminder_set": reminder, "appointment_record": appointments.record, "today": today}
