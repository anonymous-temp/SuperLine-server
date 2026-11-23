"""Scheduling and time tools backed by the hospital and durable reminders."""
from datetime import date, datetime, timedelta

from .. import clock, db, ledger
from ..appapi.date_context import weekday
from ..hospital import bookings, capacity
from .memory import local_habits


def _preferences(patient):
    relevant = []
    for line in local_habits(patient):
        text = line.get("text", "") if isinstance(line, dict) else line
        if isinstance(text, str) and any(word in text for word in ("预约", "复诊", "挂号", "抽血", "打针", "注射", "到院", "出门")):
            relevant.append(text[:100])
    return relevant[:5]


async def constraints(patient, args):
    now = clock.real.now()
    when = date.fromisoformat(ledger.observed(args["date"], allow_future=True)[:10]) if "date" in args else now.date()
    services = dict.fromkeys(args.get("services") or capacity.SERVICES)
    hours, times, reasons = {}, {}, {}
    for service in services:
        spec = capacity.SERVICES[service]
        reason = reasons[service] = capacity.closed_reason(when, service)
        hours[service] = {"opens": None if reason else spec["times"][0],
                          "last_slot": None if reason else spec["times"][-1],
                          # The regular slot grid lets a client name a half-day's first slot; free ones are in available_times.
                          "times": [] if reason else list(spec["times"]),
                          "prep": spec["prep"], "place": spec["place"],
                          "open": reason is None, "closed_reason": reason}
        slots = bookings.slots(service, when, now=now) if reason is None else []
        times[service] = list(dict.fromkeys(item["time"] for item in slots))
    open_day = any(reason is None for reason in reasons.values())
    next_injection = bookings.next_injection(patient, now=now)
    name = weekday(when)
    data = {"date": when.isoformat(), "weekday": name, "services": hours, "open": open_day,
            "closed_reason": None if open_day else next(iter(reasons.values())),
            "available_times": times, "next_injection": next_injection["date"] if next_injection else None,
            "injection_cycle_days": bookings.INJECTION_CYCLE_DAYS
            if next_injection and next_injection["source"] == "injection_schedule" else None,
            "fasting_hours": 8 if "lab" in services else None, "preferences": _preferences(patient)}
    return {"data": data, "say": f"{data['date']} {name}。"}


def rollout(patient, args):
    when = date.fromisoformat(ledger.observed(args["date"], allow_future=True))
    if not args["services"]:
        raise ledger.RuleError("invalid_argument", "请至少选择一项预约服务")
    data = capacity.plans(when, args["services"], bookings.slots)
    closed = next((reason for service in args["services"] if (reason := capacity.closed_reason(when, service))), None)
    say = ("排队多久、几点能走，都是估计。" if data["routes"] else
           closed or "这天排不开，换一天吧。")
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
    return {"data": {"date": now.date().isoformat(), "bookings": bookings.list_bookings(patient, status="booked")[:10],
                     "next_injection": injection["date"] if injection else None, "reminders": [dict(row) for row in reminders],
                     "next_reminder_cursor": offset + REMINDER_PAGE if more else None}}


HANDLERS = {"sched_constraints": constraints, "sched_rollout": rollout,
            "booking_propose": bookings.propose, "booking_submit": bookings.submit,
            "reminder_set": reminder, "today": today}
