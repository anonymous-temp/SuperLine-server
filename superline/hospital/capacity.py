"""Clinic schedules, slot capacity, and a seeded visit-queue simulation."""
import hashlib
import itertools
import math
import random
from datetime import date, timedelta

from .. import clock

SERVICES = {
    "lab": {
        "label": "抽血", "capacity": 12, "place": "门诊楼一层检验科",
        "times": ("07:30", "08:00", "08:30", "09:00", "09:30", "10:00", "10:30"),
        "prep": "医生要求空腹的话，抽血前 8 小时别吃东西。",
        "service_min": (4, 1.5),
    },
    "inject": {
        "label": "打针", "capacity": 6, "place": "门诊楼一层注射室",
        "times": ("08:00", "08:30", "09:00", "09:30", "10:00", "10:30", "11:00", "14:00", "14:30", "15:00", "15:30"),
        "prep": "带上药和注射单，到了听注射室安排。",
        "service_min": (26, 4),
    },
    "clinic": {
        "label": "泌尿外科复诊", "capacity": 1, "place": "门诊楼二层泌尿外科",
        "times": ("08:30", "09:00", "09:30", "10:00", "10:30", "14:00", "14:30", "15:00"),
        "prep": "带上就诊卡和最近的化验单。",
        "service_min": (17, 5),
    },
}
PEAK = {
    "lab": {"07:30": .35, "08:00": .95, "08:30": .9, "09:00": .85, "09:30": .7, "10:00": .5, "10:30": .3},
    "inject": {"08:00": .4, "08:30": .95, "09:00": .8, "09:30": .85, "10:00": .7, "10:30": .6,
               "11:00": .4, "14:00": .5, "14:30": .45, "15:00": .4, "15:30": .3},
}
DOCTORS = {
    "D000001": {"name": "陈立群", "title": "主任医师", "hours": {3: "am", 1: "pm"}, "focus": "前列腺疾病与术后随访"},
    "D000002": {"name": "许蔚", "title": "副主任医师", "hours": {0: "am", 2: "am", 4: "am"}, "focus": "排尿障碍与尿控康复"},
}
CLOSURES = {("2026-11-25", "D000002"): "2026 年 11 月 25 日上午，许蔚副主任医师停诊。请另选日期。"}


def closed_reason(day, service=None, doctor=None):
    if day.weekday() == 6:
        return "临江医院周日不开放。"
    if service == "clinic":
        doctors = (doctor,) if doctor else DOCTORS
        if not any(key in DOCTORS and day.weekday() in DOCTORS[key]["hours"] and (day.isoformat(), key) not in CLOSURES
                   for key in doctors):
            return next((CLOSURES[(day.isoformat(), key)] for key in doctors
                         if (day.isoformat(), key) in CLOSURES), "当天没有泌尿外科复诊。")
    return None


def clinic_half_day(day, time):
    """True when some urology doctor sits the half-day of `time` on `day` (and is not on leave)."""
    half = "am" if time < "12:00" else "pm"
    return any(spec["hours"].get(day.weekday()) == half and (day.isoformat(), key) not in CLOSURES
               for key, spec in DOCTORS.items())


def load(service, day, time, doctor=None):
    if closed_reason(day, service, doctor):
        return 1.0
    key = f"{service}|{day}|{(doctor or '') + time}"
    fraction = int(hashlib.md5(key.encode(), usedforsecurity=False).hexdigest()[:6], 16) / 0xFFFFFF
    if service == "clinic":
        return float(fraction < .55)
    peak = PEAK[service][time]
    return 1.0 if peak > .9 else min(.98, max(.05, peak + (fraction - .5) * .3))


def available(item, reserved=0, *, now=None):
    service, when, time = item["service"], item["date"], item["time"]
    spec = SERVICES[service]
    if time not in spec["times"]:
        return 0
    now = now or clock.real.now()
    day = date.fromisoformat(when)
    if day < now.date() or (day == now.date() and time <= now.strftime("%H:%M")):
        return 0
    doctor = item.get("doctor")
    if closed_reason(day, service, doctor):
        return 0
    if service == "clinic":
        half = "am" if time < "12:00" else "pm"
        if doctor not in DOCTORS or DOCTORS[doctor]["hours"].get(day.weekday()) != half:
            return 0
    return max(0, round(spec["capacity"] * (1 - load(service, day, time, doctor))) - reserved)


def slot_key(item):
    return item["service"], item["date"], item["time"], item.get("doctor")


def minutes(time):
    hours, minutes = map(int, time.split(":"))
    return 60 * hours + minutes


def simulate(steps, samples=1000, seed=7):
    """Sum on-site time across each simulated route, including split-day visits."""
    rng = random.Random(seed)
    visits = []
    for _, items in itertools.groupby(sorted(steps, key=lambda item: (item["date"], item["time"])),
                                     key=lambda item: item["date"]):
        visits.append([(minutes(item["time"]),
                        load(item["service"], date.fromisoformat(item["date"]), item["time"], item.get("doctor")),
                        SERVICES[item["service"]]["service_min"]) for item in items])
    durations, departures = [], []
    for _ in range(samples):
        duration = 0
        for visit in visits:
            current = start = visit[0][0] - 10
            for slot, congestion, service_time in visit:
                delay = 20 if current > slot + 15 else 0
                queue = (4 + 38 * congestion ** 2) * math.exp(rng.gauss(0, .45))
                current = max(current, slot) + queue + delay + max(2, rng.gauss(*service_time)) + 5
            duration += current - start
        durations.append(duration)
        departures.append(current)
    durations.sort()
    departures.sort()
    departure = int(departures[samples // 2])
    return {
        "minutes_median": round(durations[samples // 2]),
        "minutes_p90": round(durations[int(samples * .9)]),
        "leave_by": f"{departure // 60:02}:{departure % 60:02}" if len(visits) == 1 else None,
        "trips": len(visits),
    }


def plans(day, services, options):
    routes, seen = [], set()
    order = [svc for svc in ("lab", "inject", "clinic") if svc in services]

    def build(start="", split=False):
        selected = []
        for index, service in enumerate(order):
            when = day + timedelta(days=int(split and index > 0))
            after = selected[-1]["time"] if selected and selected[-1]["date"] == when.isoformat() else ""
            candidates = [item for item in options(service, when) if item["time"] >= start and item["time"] > after]
            if not candidates:
                return []
            selected.append(candidates[0])
        return selected

    for name, steps in (("尽早办完", build()), ("晚点出门", build("09:00")), ("分两趟", build(split=True))):
        key = tuple(slot_key(item) for item in steps)
        if not key or key in seen:
            continue
        seen.add(key)
        routes.append({"name": name, "steps": steps, **simulate(steps),
                       "fasting_until": next((item["time"] for item in steps if item["service"] == "lab"), None)})
    if routes:
        best = min(routes, key=lambda route: (route["trips"], route["minutes_median"]))
        for route in routes:
            route["recommended"] = route is best
    return {"date": day.isoformat(), "samples": 1000, "estimate": True, "routes": routes}
