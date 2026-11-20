"""Scheduling and time tools backed by the hospital and durable reminders."""
import asyncio
from datetime import date, datetime

from .. import clock, db, ledger
from ..hospital import bookings, capacity
from ..integrations.base import Unavailable
from ..integrations.memory import MemoryRejected
from .memory import open_context


async def _preferences(patient):
    try:
        context, _ = await asyncio.wait_for(open_context(patient), 2)
    except (TimeoutError, ModuleNotFoundError, NotImplementedError, MemoryRejected, Unavailable):
        return None
    relevant = []
    for line in context.get("habits", []):
        text = line.get("text", "") if isinstance(line, dict) else line
        if isinstance(text, str) and any(word in text for word in ("预约", "复诊", "挂号", "抽血", "打针", "注射", "到院", "出门")):
            relevant.append(text[:100])
    return relevant[:5]


async def constraints(patient, args):
    when = ledger.observed(args.get("date"), allow_future=True)
    services = dict.fromkeys(args.get("services") or capacity.SERVICES)
    hours = {}
    for service in services:
        spec = capacity.SERVICES[service]
        hours[service] = {"opens": spec["times"][0], "last_slot": spec["times"][-1],
                          "prep": spec["prep"], "place": spec["place"]}
    next_injection = bookings.next_injection(patient)
    preferences = await _preferences(patient)
    result = {"data": {"date": when, "services": hours, "next_injection": next_injection,
                       "injection_cycle_days": 84 if next_injection else None, "fasting_hours": 8 if "lab" in services else None,
                       "preferences": preferences or []}}
    if preferences is None:
        result["warnings"] = ["偏好暂时取不到"]
    return result


def rollout(patient, args):
    when = date.fromisoformat(ledger.observed(args["date"], allow_future=True))
    if not args["services"]:
        raise ledger.RuleError("invalid_argument", "请至少选择一项预约服务")
    data = capacity.plans(when, args["services"], bookings.slots)
    say = "排队和离院时间是估计值。" if data["routes"] else "当天没有可用的组合，请换一个日期。"
    return {"data": data, "say": say}


def reminder(patient, args):
    def operation(conn, effects):
        parsed = ledger.observed(args["at"], allow_future=True)
        if len(parsed) == 10 or not args["text"].strip():
            raise ledger.RuleError("invalid_argument", "请填写提醒内容和带时区的时间")
        when = clock.real.iso(datetime.fromisoformat(parsed))
        # Natural-key guard: the same reminder (same time, same text once whitespace is ignored) is set only once,
        # even when the model retries with a new request id.
        norm = "".join(args["text"].split())
        for row in conn.execute("SELECT id, text FROM reminders WHERE patient=? AND at=? AND fired_at IS NULL", (patient, when)):
            if "".join(str(row[1]).split()) == norm:
                return {"data": {"id": row[0], "at": when, "text": row[1], "status": "already_set"},
                        "say": "这个提醒已经设过了，不用再设。"}
        reminder_id = conn.execute(
            "INSERT INTO reminders(patient,at,text,created_at) VALUES (?,?,?,?)",
            (patient, when, args["text"], clock.real.iso()),
        ).lastrowid
        return {"data": {"id": reminder_id, "at": when, "text": args["text"]}, "say": "提醒已设置。"}

    return ledger.write(patient, args["request_id"], "reminder_set", operation, arguments=args)


def today(patient, args):
    reminders = db.connect().execute("SELECT id,at,text FROM reminders WHERE patient=? AND fired_at IS NULL ORDER BY at LIMIT 10",
                                     (patient,)).fetchall()
    return {"data": {"date": clock.real.today().isoformat(), "bookings": bookings.list_bookings(patient, status="booked")[:10],
                     "next_injection": bookings.next_injection(patient), "reminders": [dict(row) for row in reminders]}}


HANDLERS = {"sched_constraints": constraints, "sched_rollout": rollout,
            "booking_propose": bookings.propose, "booking_submit": bookings.submit,
            "reminder_set": reminder, "today": today}
