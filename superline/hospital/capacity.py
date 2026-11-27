"""Clinic schedules, slot capacity, and a seeded visit-queue simulation."""
import hashlib
import itertools
import json
import math
import random
from datetime import date, timedelta
from pathlib import Path

from .. import clock

DIRECTORY = json.loads((Path(__file__).resolve().parents[2] / "data/hospital/directory.json").read_text(encoding="utf-8"))
HOSPITAL_NAME = DIRECTORY["name"]
SERVICES = DIRECTORY["services"]
DEPARTMENTS = DIRECTORY["departments"]
DOCTORS = DIRECTORY["doctors"]
CLOSURES = {(entry["date"], entry["doctor"]): entry["notice"] for entry in DIRECTORY["closures"]}


def is_clinic(service):
    return SERVICES.get(service, {}).get("kind") == "clinic"


def doctor_department(doctor):
    return DOCTORS.get(doctor, {}).get("department")


def service_spec(service, department=None):
    if is_clinic(service):
        return DEPARTMENTS.get(department, {}).get("clinic")
    return SERVICES[service]


def clinic_doctors(department, doctor=None):
    if doctor:
        return [doctor] if doctor_department(doctor) == department else []
    return [key for key in DOCTORS if doctor_department(key) == department]


def half_day(time):
    return "am" if time < "12:00" else "pm"


def clinic_hours(day, doctor):
    if (day.isoformat(), doctor) not in CLOSURES:
        return DOCTORS[doctor]["hours"].get(str(day.weekday()))


def closed_reason(day, service=None, doctor=None, *, department=None):
    if reason := DIRECTORY["closed_weekdays"].get(str(day.weekday())):
        return reason
    if is_clinic(service):
        department = department or doctor_department(doctor)
        doctors = clinic_doctors(department, doctor)
        if not any(clinic_hours(day, key) for key in doctors):
            return next((CLOSURES[(day.isoformat(), key)] for key in doctors if (day.isoformat(), key) in CLOSURES),
                        "当天没有复诊门诊。")
    return None


def load(service, day, time, doctor=None):
    if closed_reason(day, service, doctor):
        return 1.0
    key = f"{service}|{day}|{(doctor or '') + time}"
    fraction = int(hashlib.md5(key.encode(), usedforsecurity=False).hexdigest()[:6], 16) / 0xFFFFFF
    if is_clinic(service):
        return float(fraction < .55)
    peak = SERVICES[service].get("peak", {}).get(time, .5)
    return 1.0 if peak > .9 else min(.98, max(.05, peak + (fraction - .5) * .3))


def available(item, reserved=0, *, now=None):
    service, when, time = item["service"], item["date"], item["time"]
    doctor = item.get("doctor")
    department = doctor_department(doctor)
    spec = service_spec(service, department)
    if not spec or time not in spec["times"]:
        return 0
    now = now or clock.real.now()
    day = date.fromisoformat(when)
    if day < now.date() or (day == now.date() and time <= now.strftime("%H:%M")):
        return 0
    if closed_reason(day, service, doctor):
        return 0
    if is_clinic(service) and clinic_hours(day, doctor) != half_day(time):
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
                        service_spec(item["service"], doctor_department(item.get("doctor")))["service_min"]) for item in items])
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
    order = [svc for svc in SERVICES if svc in services]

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
                       "fasting_until": next((item["time"] for item in steps if SERVICES[item["service"]].get("fasting_hours")), None)})
    if routes:
        best = min(routes, key=lambda route: (route["trips"], route["minutes_median"]))
        for route in routes:
            route["recommended"] = route is best
    return {"date": day.isoformat(), "samples": 1000, "estimate": True, "routes": routes}
