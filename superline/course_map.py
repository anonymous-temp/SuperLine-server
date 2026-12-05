"""The course map (病程路线图, docs/design/course-map.md): the stations behind (the person's own record), now (the
forecast engine), the next stations (follow-up dates, the person's plan and early-warning thresholds) and the branches
if the course changes (live guideline lookup and trial prescreen, each with its citation).

Every number comes from the ledger or from `superline.wm`; medical content comes from the disease spec's `course` block,
each item with a source from that spec's `sources`. Page text is built from data fields and fixed templates over them.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime, time, timedelta

from starlette.concurrency import run_in_threadpool

from . import clock, db, ledger, points, profile, wm
from .appapi import inbox
from .hospital import bookings
from .tools import appointments, care, knowledge, schedule, trials
from .tools.overview import SCALE_NAMES

log = logging.getLogger("superline.course_map")

FORECAST_PATHS = 1000
GUIDELINE_TTL = timedelta(days=7)
GUIDELINE_RETRY = timedelta(minutes=15)
GUIDELINE_LIMIT = 3
EXCERPT_CHARS = 240
TRIALS_SHOWN = 3
BEHIND_SHOWN = 12
REMINDERS_SHOWN = 3
REMINDER_DAYS = 14
REMINDER_HOUR = 9
CHAT_REPEAT = timedelta(seconds=60)
CONDITIONAL_ON = "按你现在的情况和记录，从今天算起"
ESTIMATE_LABEL = "参考模型的估计"
DONE_BOOKINGS = {"attended", "completed", "done", "finished"}
GROUP_KINDS = {"stage": "diagnosis", "path": "diagnosis", "treat": "treatment", "drug": "treatment",
               "drugs": "treatment", "visit": "visit", "visits": "visit", "ae": "event"}
EVENT_POINTS = {"x_note", "x_symptom"}
SKIP_POINTS = {"x_care_team"}
SCALE_POINTS = {point for keys in care.SCALES.values() for point in keys}
TITLES = {"diagnosis": "诊断", "treatment": "治疗", "panel": "化验", "visit": "就诊", "event": "记录", "questionnaire": "问卷"}


class MapError(ledger.RuleError):
    """An action that no longer exists on the person's map."""


# --- pure helpers ------------------------------------------------------------------------------------------------

def day_text(value) -> str:
    if isinstance(value, str) and len(value) == 7:
        return f"{int(value[5:7])} 月"
    when = value if isinstance(value, date) else date.fromisoformat(str(value)[:10])
    return f"{when.month} 月 {when.day} 日"


def number_text(value, decimals=None) -> str:
    if decimals is not None:
        return f"{value:.{decimals}f}"
    return f"{value:g}" if isinstance(value, (int, float)) else str(value)


def source_entry(spec, source_id) -> dict:
    """The cited source as data: id, text, url and a plain-language label where the spec has one."""
    row = next(row for row in spec.raw.get("sources", ()) if row["id"] == source_id)
    return {key: row[key] for key in ("id", "text", "url", "zh") if key in row}


def model_sources(spec) -> list[dict]:
    found = []

    def walk(value):
        if isinstance(value, dict):
            if isinstance(value.get("source"), str) and value["source"] not in found:
                found.append(value["source"])
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(spec.model)
    return [source_entry(spec, source_id) for source_id in found]


def marker_threshold(spec, nadir: float) -> float:
    """The marker value from which the engine's current-state rule gives progression any probability: above
    `nadir × (1 + rise_from_nadir)` (rising) and above `progression_ratio_upper_normal × upper_normal / 2`
    (`p = marker / (ratio × upper) − 0.5 > 0`). With the spec's ratio of 2 this is the design's formula
    `max(upper_normal, nadir × (1 + rise_from_nadir))`."""
    rule = spec.model["current_state"]
    floor = rule["progression_ratio_upper_normal"] * spec.outcome["upper_normal"] / 2
    return max(floor, nadir * (1 + rule["rise_from_nadir"]))


def goal_at(spec, goal: dict, horizons) -> list[dict]:
    """The engine's goal probability at each horizon: `p_by_week[N]` is the share still holding a keep goal (no
    progression by week N) or already holding a reach goal, as `goal_distribution` reports it."""
    template = spec.raw["course"]["goal_zh"]
    key = "still" if spec.goal["kind"] == "keep" else "reached"
    rows = []
    for weeks in horizons:
        p = goal["p_by_week"][weeks] if weeks < len(goal["p_by_week"]) else None
        if p is None:
            continue
        # A share of FORECAST_PATHS paths: four decimals hold it exactly.
        p = round(p, 4)
        percent = round(100 * p)
        rows.append({"weeks": weeks, key: p, "p": p, "percent": percent,
                     "text": template.format(weeks=weeks, value=percent_text(p, percent))})
    return rows


def chances(template: str, goal_rows: list[dict]) -> list[dict]:
    """The chance that the course leaves the goal path by each horizon: the complement of the engine's goal share."""
    rows = []
    for row in goal_rows:
        p = round(1.0 - row["p"], 4)
        percent = 100 - row["percent"]
        rows.append({"weeks": row["weeks"], "p": p, "percent": percent,
                     "text": template.format(weeks=row["weeks"], value=percent_text(p, percent))})
    return rows


def percent_text(p: float, percent: int) -> str:
    """An estimate is never shown as certain: shares that round to 0 or 100 read 不到 1% / 超过 99%."""
    if percent >= 100 or (percent == 99 and p >= 0.995):
        return "超过 99%"
    if percent <= 0:
        return "不到 1%"
    return f"{percent}%"


def follow_up_weeks(spec, item) -> int:
    if "every_weeks" in item:
        return int(item["every_weeks"])
    return int(spec.actions[item["every_weeks_from_action"]]["default"])


def reminder_time(due: date, now: datetime) -> datetime:
    """09:00 on the due day, or the next 09:00 when that has passed."""
    at = datetime.combine(due, time(REMINDER_HOUR), tzinfo=clock.TZ)
    if at <= now:
        at = datetime.combine(now.date(), time(REMINDER_HOUR), tzinfo=clock.TZ)
        if at <= now:
            at += timedelta(days=1)
    return at


def _excerpt(text) -> str | None:
    if not isinstance(text, str) or not text.strip():
        return None
    first = text.strip().split("\n\n", 1)[0].strip()
    return first if len(first) <= EXCERPT_CHARS else first[:EXCERPT_CHARS - 1] + "…"


def public(value):
    """The map without the server-side action payloads (keys starting with `_`)."""
    if isinstance(value, dict):
        return {key: public(item) for key, item in value.items() if not key.startswith("_")}
    if isinstance(value, list):
        return [public(item) for item in value]
    return value


def model_view(value):
    """What the chat model reads: no curves, no recorded series, no page actions, no machine metadata."""
    if isinstance(value, dict):
        return {key: model_view(item) for key, item in value.items()
                if key not in {"curve", "history", "actions", "start", "estimate", "model"} and not key.startswith("_")}
    if isinstance(value, list):
        return [model_view(item) for item in value]
    return value


def _chat(action_id, label, speak, hint, kind="task_receipt"):
    return {"id": action_id, "kind": "chat", "label": label, "_inbox": kind, "_speak": speak[:120], "_hint": hint[:600]}


def _said(title):
    return f"你点了路线图上的「{title}」，我来看看。"


# --- stations behind ---------------------------------------------------------------------------------------------

def _behind_kind(point, value):
    if point in SKIP_POINTS:
        return None
    if point in SCALE_POINTS:
        return "questionnaire"
    if point in ledger.LAB_POINTS:
        return "panel" if type(value) in (int, float) else None
    if point in EVENT_POINTS:
        return "event"
    info = points.ALL.get(point)
    return GROUP_KINDS.get(info.group) if info else None


def _value_row(fact):
    value = fact["value"]
    row = {"point": fact["point"], "name": fact["name"],
           "value": "、".join(map(str, value)) if isinstance(value, list) else value}
    unit = fact.get("unit") or (points.ALL[fact["point"]].unit if fact["point"] in points.ALL else "")
    if type(value) in (int, float) and unit:
        row["unit"] = unit
    if fact.get("flag") and fact.get("flag_source") == "reference_range":
        row["flag"] = fact["flag"]
    return row


def _values_text(values, limit=3):
    parts = [f"{row['name']} {number_text(row['value'])}{(' ' + row['unit']) if row.get('unit') else ''}"
             for row in values[:limit]]
    more = len(values) - limit
    return " · ".join(parts) + (f" 等 {len(values)} 项" if more > 0 else "")


def behind(patient, now) -> tuple[list[dict], int]:
    """Dated stations from the ledger (one per day and kind), the condition's treatment start and past visits."""
    groups = {}
    facts = [fact for fact in ledger.patient_facts(patient, now=now) if fact["source_kind"] != "sim"]
    # A mirrored copy of one observation under a second point (same source, time and value) is shown once.
    observed = {(fact["point"], fact["source_ref"], ledger.display_observed(fact), json.dumps(fact["value"]))
                for fact in facts}
    for fact in facts:
        original = ledger.LAB_MIRRORS.get(fact["point"])
        when = ledger.display_observed(fact)
        if original and (original, fact["source_ref"], when, json.dumps(fact["value"])) in observed:
            continue
        kind = _behind_kind(fact["point"], fact["value"])
        if kind is None:
            continue
        day = when[:10]
        group = groups.setdefault((day, kind), {"values": [], "texts": []})
        group["values"].append(_value_row(fact))
        if fact.get("source_text") and fact["source_text"] not in group["texts"]:
            group["texts"].append(fact["source_text"])
    stations = []
    for (day, kind), group in groups.items():
        values = list(reversed(group["values"]))
        title = TITLES[kind]
        if kind == "event" and len(values) == 1:
            title = values[0]["name"]
        stations.append({"id": f"behind:{day}:{kind}", "date": day, "kind": kind, "title": title,
                         "detail": "；".join(group["texts"]) or None, "values": values, "source": "ledger"})
    condition = profile.value(patient, "condition") or {}
    if condition.get("started_on") and condition.get("regimen"):
        stations.append({"id": f"behind:{condition['started_on']}:treatment:start", "date": condition["started_on"],
                         "kind": "treatment", "title": "开始治疗", "detail": None,
                         "values": [{"name": "治疗方案", "value": condition["regimen"]}], "source": "condition"})
    stations.extend(_past_visits(patient, now))
    stations.sort(key=lambda row: (row["date"], row["id"]))
    shown = stations[-BEHIND_SHOWN:]
    for row in shown:
        summary = _values_text(row["values"]) if row["values"] else row["title"]
        row["actions"] = [_chat(f"chat:{row['id']}", "问问这一站", _said(f"{day_text(row['date'])} {row['title']}"),
                                f"用户在路线图上点了 {row['date']} 这一站（{row['title']}：{summary}）。"
                                "先现查记录，再用“你”说说这一站是怎么回事、和前后比怎么样，不下诊断。")]
    return shown, len(stations) - len(shown)


def _past_visits(patient, now):
    today = now.date().isoformat()
    rows = []
    if profile.simulated_hospital(patient):
        for row in bookings.list_bookings(patient):
            if row["date"] < today and (row["status"] in DONE_BOOKINGS or row["status"] == "booked"):
                rows.append({"id": f"behind:{row['date']}:visit:{row['id']}", "date": row["date"], "kind": "visit",
                             "title": bookings.booking_label(row), "detail": row["time"], "values": [],
                             "source": "booking"})
    for row in db.connect().execute(
            """SELECT id,date,time,place,department,doctor,purpose FROM external_appointments
               WHERE patient=? AND date<? ORDER BY date DESC,time DESC,id DESC LIMIT ?""",
            (patient, today, BEHIND_SHOWN)):
        detail = " · ".join(filter(None, (row["time"], row["department"], row["doctor"], row["place"])))
        rows.append({"id": f"behind:{row['date']}:visit:a{row['id']}", "date": row["date"], "kind": "visit",
                     "title": row["purpose"], "detail": detail, "values": [], "source": "appointment"})
    return rows


# --- now ---------------------------------------------------------------------------------------------------------

def _recorded(patient, keys, now):
    rows = []
    for key in keys:
        for fact in ledger.patient_facts(patient, point=key, now=now):
            if type(fact["value"]) in (int, float):
                rows.append({"date": ledger.display_observed(fact)[:10], "value": fact["value"], "id": fact["id"]})
    rows.sort(key=lambda row: (row["date"], row["id"]))
    return [{"date": row["date"], "value": row["value"]} for row in rows]


def _forecast(patient, spec, now, weeks, scenario=None):
    return wm.predict({"patient": patient, "weeks": weeks, "n": FORECAST_PATHS, "stream": False, "scenario": scenario},
                      now=now)


def current(patient, spec, inputs, now) -> tuple[dict, list[str]]:
    """Where the person stands (weeks on, state, the marker and its engine curve, goal probabilities) and the missing
    inputs in plain words."""
    course = spec.raw["course"]
    missing = []
    code, message = wm.input_gaps(patient, spec, inputs)
    if code:
        missing.append(message)
    horizons = course["horizons_weeks"]
    forecast = _forecast(patient, spec, now, max(horizons))
    known = forecast.get("reason") is None
    goal = goal_at(spec, forecast["goal"], horizons) if known else []
    keys = [spec.model["marker_points"]["primary"]] if spec.kind == "markov_marker" else list(spec.outcome["points"])
    history = _recorded(patient, keys, now)
    info = points.ALL.get(keys[0])
    marker = {"point": keys[0], "name": spec.outcome["zh"], "unit": spec.outcome.get("unit", ""),
              "latest": history[-1] if history else None, "first": history[0] if history else None,
              "history": history[-31:], "curve": forecast["quantiles"] if known else None,
              "label": info.name if info else spec.outcome["zh"]}
    if spec.kind == "markov_marker" and history:
        low = min((row for row in history if row["value"] > 0), key=lambda row: (row["value"], row["date"]), default=None)
        marker["nadir"] = low
    state = None
    if inputs is not None and inputs.level is not None:
        state = {"id": spec.states[inputs.level]["id"], "zh": spec.states[inputs.level]["zh"]}
    share = None
    if spec.kind == "markov_marker" and inputs is not None and inputs.known:
        share = {row["id"]: round(p, 4) for row, p in zip(spec.states, inputs.probs)}
    weeks_on = round(inputs.week, 1) if inputs is not None and inputs.week is not None else None
    if weeks_on is None and not code:
        missing.append(f"缺少起算的日子，「{spec.raw['time_on']['zh']}」算不出来。")
    now_station = {
        "weeks_on": weeks_on, "time_on_zh": spec.raw["time_on"]["zh"], "state": state, "state_share": share,
        "marker": marker, "goal": goal, "goal_definition": spec.goal["zh"],
        "conditional_on": CONDITIONAL_ON, "label": ESTIMATE_LABEL,
        "model": {"id": spec.id, "version": spec.model["version"], "estimate": True, "sources": model_sources(spec)},
    }
    said = "；".join(row["text"] for row in goal) or "暂时算不出"
    weeks_text = f"{spec.raw['time_on']['zh']} {weeks_on:g}；" if weeks_on is not None else ""
    now_station["actions"] = [_chat("chat:now", "讲给我听", _said("现在"),
                                    f"用户在路线图上点了「现在」，想听你讲讲。{weeks_text}{said}（{CONDITIONAL_ON}，"
                                    f"{ESTIMATE_LABEL}）。先用 course_map 现查，再用“你”讲清这些数怎么来的、"
                                    "是什么意思，不承诺结果。")]
    return now_station, missing


# --- next stations -----------------------------------------------------------------------------------------------

def _upcoming_bookings(patient, today):
    if not profile.simulated_hospital(patient):
        return []
    return [row for row in bookings.list_bookings(patient, status="booked") if row["date"] >= today.isoformat()]


def follow_ups(patient, spec, now, booked_rows) -> tuple[list[dict], list[str], set]:
    today = now.date()
    stations, missing, used = [], [], set()
    for item in spec.raw["course"].get("follow_up", ()):
        weeks = follow_up_weeks(spec, item)
        title = item["zh"] + (f" · {item['detail_zh']}" if item.get("detail_zh") else "")
        facts = (fact for key in item.get("anchor_points", ())
                 for fact in ledger.patient_facts(patient, point=key, now=now, limit=1) if fact["source_kind"] != "sim")
        latest = max(facts, key=lambda fact: (fact["observed_at"], fact["id"]), default=None)
        if latest is None:
            missing.append(f"没有{item.get('detail_zh') or item['zh']}的记录，下次{item['zh']}的日子算不出来。")
            continue
        due = date.fromisoformat(latest["observed_at"][:10]) + timedelta(weeks=weeks)
        last = ledger.display_observed(latest)[:10]
        booking = next((row for row in booked_rows if row["service"] in item.get("booking_services", ())), None)
        if booking:
            used.add(booking["id"])
        station = {"id": item["id"], "kind": "follow_up", "title": title, "date": due.isoformat(),
                   "days_left": (due - today).days,
                   "basis": {"last": last, "weeks": weeks, "text": f"上次 {day_text(last)} + {weeks} 周"},
                   "booked": {"date": booking["date"], "time": booking["time"], "label": bookings.booking_label(booking)}
                   if booking else None, "source": source_entry(spec, item["source"])}
        actions = []
        if not booking:
            at = reminder_time(due, now)
            actions.append({"id": f"remind:{item['id']}", "kind": "reminder", "label": "到时提醒我",
                            "_reminder": {"at": clock.real.iso(at), "request_id": f"course:{item['id']}:{due.isoformat()}",
                                          "text": f"该{item['zh']}了（上次 {day_text(last)}，间隔 {weeks} 周）"}})
            actions.append(_chat(f"chat:book:{item['id']}", f"约{item['zh']}", _said(f"约{item['zh']}"),
                                 f"用户在路线图上点了「约{item['zh']}」。按记录，下次{item['zh']}在 {due.isoformat()} 前后"
                                 f"（上次 {last}，间隔 {weeks} 周）。问清想约哪天、在哪里，帮着约上或记下。"))
        station["actions"] = actions
        stations.append(station)
    return stations, missing, used


def plan_stations(patient, now, booked_rows, used) -> list[dict]:
    """The person's own plan: bookings, appointments, the next injection, questionnaires and near reminders."""
    today = now.date()
    rows = []
    for row in booked_rows:
        if row["id"] in used:
            continue
        label = bookings.booking_label(row)
        rows.append({"id": f"booking:{row['id']}", "kind": "booked", "title": label, "date": row["date"],
                     "time": row["time"], "detail": None, "source": "booking",
                     "actions": [_chat(f"chat:booking:{row['id']}", "要准备什么", _said(label),
                                       f"用户在路线图上点了 {row['date']} {row['time']} 的{label}。"
                                       "说说这次要准备什么、几点到哪里。")]})
    linked = set()
    for row in appointments.upcoming(patient, today):
        linked.add(row["reminder_id"])
        detail = " · ".join(filter(None, (row["department"], row["doctor"], row["place"])))
        rows.append({"id": f"appointment:{row['id']}", "kind": "booked", "title": row["purpose"], "date": row["date"],
                     "time": row["time"], "detail": detail or None, "source": "appointment",
                     "actions": [_chat(f"chat:appointment:{row['id']}", "要准备什么", _said(row["purpose"]),
                                       f"用户在路线图上点了 {row['date']} {row['time']} 的预约（{row['purpose']}，"
                                       f"{detail}）。说说这次要准备什么。")]})
    plan = wm.care_plan(patient)
    if plan.get("next_injection"):
        injection = bookings.next_injection(patient, now=now)
        if injection and injection["source"] != "booking":
            title = "打针" + (f" · {injection['drug']}" if injection.get("drug") else "")
            due = date.fromisoformat(injection["date"])
            rows.append({"id": "injection", "kind": "injection", "title": title, "date": injection["date"],
                         "days_left": (due - today).days, "detail": None, "source": "plan",
                         "basis": {"last": injection["last_date"], "days": injection["every_days"],
                                   "text": f"上次 {day_text(injection['last_date'])} + {injection['every_days']} 天"},
                         "actions": [{"id": "remind:injection", "kind": "reminder", "label": "到时提醒我",
                                      "_reminder": {"at": clock.real.iso(reminder_time(due, now)),
                                                    "request_id": f"course:injection:{injection['date']}",
                                                    "text": f"该打针了（上次 {day_text(injection['last_date'])}，"
                                                            f"间隔 {injection['every_days']} 天）"}}]})
    for scale in care.planned_scales(patient, now):
        keys = care.SCALES[scale]
        facts = (fact for key in keys for fact in ledger.patient_facts(patient, point=key, now=now, limit=1))
        latest = max(facts, key=lambda fact: (fact["observed_at"], fact["id"]), default=None)
        due = (date.fromisoformat(latest["observed_at"][:10]) + timedelta(days=care.INTERVALS[scale])
               if latest else today)
        last = ledger.display_observed(latest)[:10] if latest else None
        name = f"{SCALE_NAMES[scale]} 问卷"
        rows.append({"id": f"scale:{scale}", "kind": "questionnaire", "title": name, "date": due.isoformat(),
                     "days_left": (due - today).days, "detail": f"上次 {day_text(last)}" if last else None,
                     "source": "plan", "actions": [_chat(f"chat:scale:{scale}", "现在填", _said(f"填{name}"),
                                                         f"用户在路线图上点了「填{name}」。用 scale_due 现查后，"
                                                         "陪着一题一题填。")]})
    horizon = clock.real.iso(now + timedelta(days=REMINDER_DAYS))
    shown = 0
    for row in db.connect().execute(
            "SELECT id,at,text FROM reminders WHERE patient=? AND fired_at IS NULL AND at>=? AND at<=? ORDER BY at,id",
            (patient, clock.real.iso(now), horizon)):
        if row["id"] in linked or shown >= REMINDERS_SHOWN:
            continue
        shown += 1
        rows.append({"id": f"reminder:{row['id']}", "kind": "reminder", "title": row["text"], "date": row["at"][:10],
                     "time": row["at"][11:16], "detail": None, "source": "reminder", "actions": []})
    return rows


def early_signals(patient, spec, now) -> tuple[list[dict], list[str]]:
    rows, missing = [], []
    for item in spec.raw["course"].get("early_signals", ()):
        if item["kind"] != "marker_threshold" or item.get("rule") != "current_state":
            continue
        point = item["point"]
        name = spec.outcome["zh"]
        unit = spec.outcome.get("unit", "")
        decimals = spec.outcome.get("display", {}).get("decimals", 1)
        series = wm.series(patient, point, now)
        if not series:
            missing.append(f"没有带日期的 {name} 记录，提前复查的提醒线算不出来。")
            continue
        nadir_fact, nadir = min(series, key=lambda row: (row[1], -row[0].observed.timestamp()))
        latest_fact, latest = series[-1]
        nadir_date = nadir_fact.public["observed_at"][:10]
        latest_date = latest_fact.public["observed_at"][:10]
        rule = spec.model["current_state"]
        upper = spec.outcome["upper_normal"]
        floor = rule["progression_ratio_upper_normal"] * upper / 2
        threshold = marker_threshold(spec, nadir)
        rise = round(100 * rule["rise_from_nadir"])
        shown = number_text(threshold, decimals)
        nadir_text = f"最低点 {number_text(nadir)} {unit}（{day_text(nadir_date)}）"
        floor_name = "正常上限" if floor == upper else "起算线"
        if nadir * (1 + rule["rise_from_nadir"]) >= floor:
            basis = f"按{nadir_text}高 {rise}% 算"
        else:
            basis = f"{nadir_text}高 {rise}% 还不到{floor_name} {number_text(floor)} {unit}，按{floor_name}算"
        text = item["zh"].format(threshold=shown, unit=unit)
        above = latest > threshold
        latest_text = f"最近一次 {number_text(latest)} {unit}（{day_text(latest_date)}）"
        rows.append({
            "id": item["id"], "kind": "marker_threshold", "point": point, "name": name, "unit": unit,
            "threshold": round(threshold, 3), "threshold_text": f"{shown} {unit}", "text": text, "basis_text": basis,
            "nadir": {"value": nadir, "date": nadir_date},
            "latest": {"value": latest, "date": latest_date, "text": latest_text}, "above": above,
            "rule": {"rise_from_nadir": rule["rise_from_nadir"], "upper_normal": upper,
                     "progression_ratio_upper_normal": rule["progression_ratio_upper_normal"]},
            "source": source_entry(spec, item["source"]),
            "actions": [_chat(f"chat:signal:{item['id']}", "问问 SuperLine", _said(f"{name} 提醒线"),
                              f"用户在路线图上点了「{name} 提醒线」。提醒线 {shown} {unit}（{basis}）；{latest_text}，"
                              f"{'已经超过' if above else '还没到'}。用 course_map 现查后，用“你”说清离提醒线还有多远、"
                              "超过了该怎么办，不下诊断。")],
        })
    return rows, missing


# --- branches ----------------------------------------------------------------------------------------------------

def branch_skeletons(patient, spec, goal_rows, now) -> list[dict]:
    rows = []
    for item in spec.raw["course"].get("branches", ()):
        row = {"id": item["id"], "title": item["zh"], "chances": chances(item["chance_zh"], goal_rows),
               "checks": [{"zh": entry["zh"], "source": source_entry(spec, entry["source"])}
                          for entry in item.get("checks", ())],
               "ask_doctor": [{"zh": entry["zh"], "source": source_entry(spec, entry["source"])}
                              for entry in item.get("ask_doctor", ())],
               "guidelines": [], "trials": None, "with_fork": None, "missing": [],
               "source": source_entry(spec, item["source"]),
               "_queries": list(item.get("guideline_queries", ())), "_trials": bool(item.get("trials"))}
        if fork_name := item.get("compare_fork"):
            fork = next(fork for fork in spec.forks() if fork["zh"] == fork_name)
            forecast = _forecast(patient, spec, now, max(spec.raw["course"]["horizons_weeks"]), fork["scenario"])
            if forecast.get("reason") is None:
                row["with_fork"] = {"zh": fork["zh"],
                                    "goal": goal_at(spec, forecast["goal"], spec.raw["course"]["horizons_weeks"])}
        question = "、".join(entry["zh"] for entry in row["ask_doctor"])
        row["actions"] = [_chat(f"chat:branch:{item['id']}", "整理问医生的问题", _said(item["zh"]),
                                f"用户在路线图上点了「{item['zh']}」，想准备去问医生的问题。"
                                + (f"路线图上已列的问题：{question}。" if question else "")
                                + "用 course_map 和 kb_guideline 现查，按指南（说清出处）列几条可以问医生的问题，不替医生做决定。")]
        if row["_trials"]:
            row["actions"].append(_chat(f"chat:trials:{item['id']}", "帮我看看试验", _said("看看试验"),
                                        f"用户在路线图上点了「{item['zh']}」下的临床试验。用 trial_prescreen 现查，"
                                        "说说哪些可能合适、还缺什么；能不能参加由研究医生定。", kind="trial"))
        rows.append(row)
    return rows


def _citation(row, query):
    return {"title": row.get("title"), "publisher": row.get("source"), "date": row.get("date"), "url": row.get("url"),
            "excerpt": _excerpt(row.get("text")), "query": query}


async def guideline_rows(disease: str, query: str, now: datetime):
    """Cited guideline passages for one query, cached per disease and query for 7 days. None when the lookup is
    unavailable and nothing was cached; a failed lookup is retried after GUIDELINE_RETRY, not on every request."""
    conn = db.connect()
    row = conn.execute("SELECT rows_json,fetched_at,checked_at FROM course_guidelines WHERE disease=? AND query=?",
                       (disease, query)).fetchone()
    cached = json.loads(row["rows_json"]) if row and row["rows_json"] is not None else None
    if row and cached is not None and now - datetime.fromisoformat(row["fetched_at"]) < GUIDELINE_TTL:
        return cached
    if row and now - datetime.fromisoformat(row["checked_at"]) < GUIDELINE_RETRY:
        return cached
    stamp = clock.real.iso(now)
    try:
        result = await knowledge.guideline(None, {"query": query, "limit": GUIDELINE_LIMIT})
        rows = [_citation(item, query) for item in result["data"]["results"]["list"]]
    except Exception:  # noqa: BLE001 - an unavailable lookup is shown as missing; the rest of the map stands
        log.warning("course map guideline lookup unavailable", exc_info=True)
        conn.execute("""INSERT INTO course_guidelines(disease,query,checked_at) VALUES (?,?,?)
                        ON CONFLICT(disease,query) DO UPDATE SET checked_at=excluded.checked_at""",
                     (disease, query, stamp))
        return cached
    conn.execute("""INSERT INTO course_guidelines(disease,query,rows_json,fetched_at,checked_at) VALUES (?,?,?,?,?)
                    ON CONFLICT(disease,query) DO UPDATE SET rows_json=excluded.rows_json,
                    fetched_at=excluded.fetched_at, checked_at=excluded.checked_at""",
                 (disease, query, json.dumps(rows, ensure_ascii=False), stamp, stamp))
    return rows


def trial_options(patient) -> dict:
    conditions, result, fits = trials.prescreen_fits(patient)
    if not conditions:
        return {"recruiting": None, "top": [], "missing": "还没有记录病种，试验查不了。"}
    top = [{"trial_id": card["trial_id"], "title": card["title"], "fit": card["fit"], "recruiting": card["recruiting"],
            "url": card.get("url"), "href": f"/m/foryou?trial={card['trial_id']}"} for card in fits[:TRIALS_SHOWN]]
    return {"recruiting": len(fits), "top": top, "notice": trials.NOTICE, "href": "/m/foryou?section=trials"}


async def fill_branches(patient, disease_id, rows, now):
    queries = list(dict.fromkeys(query for row in rows for query in row["_queries"]))
    found = dict(zip(queries, await asyncio.gather(*(guideline_rows(disease_id, query, now) for query in queries))))
    options = None
    if any(row["_trials"] for row in rows):
        try:
            options = await run_in_threadpool(trial_options, patient)
        except Exception:  # noqa: BLE001 - trials missing must not hide the rest of the branch
            log.exception("course map trial prescreen unavailable")
    for row in rows:
        seen = set()
        for query in row["_queries"]:
            result = found[query]
            if result is None:
                row["missing"].append("指南暂时查不到，过一会儿再看。")
                continue
            for citation in result:
                key = (citation["title"], citation["url"])
                if key not in seen:
                    seen.add(key)
                    row["guidelines"].append(citation)
        if row["_queries"] and not row["guidelines"] and not row["missing"]:
            row["missing"].append("指南里没查到相关内容。")
        if row["_trials"]:
            if options is None:
                row["missing"].append("试验暂时查不到，过一会儿再看。")
            elif options.get("missing"):
                row["missing"].append(options["missing"])
            else:
                row["trials"] = options
        row["missing"] = list(dict.fromkeys(row["missing"]))


# --- the map -----------------------------------------------------------------------------------------------------

def _section(missing, message, fn, *args, default=None):
    try:
        return fn(*args)
    except Exception:  # noqa: BLE001 - one section failing keeps the rest of the map
        log.exception("course map section failed: %s", getattr(fn, "__name__", fn))
        missing.append(message)
        return default


def _core(patient, now) -> dict:
    missing = []
    spec, inputs = _section(missing, "往后会怎样，暂时算不出来。", wm.inputs_for, patient, now, default=(None, None))
    course = spec.raw.get("course") if spec else None
    rows, more = _section(missing, "以前的记录暂时打不开。", behind, patient, now, default=([], 0))
    disease = {"id": spec.id, "zh": spec.raw["name"]["zh"], "short": spec.raw["short"]["zh"],
               "states": [{"id": state["id"], "zh": state["zh"]} for state in spec.states]} if spec else None
    doc = {"disease": disease,
           "as_of": now.date().isoformat(), "behind": rows, "behind_more": more, "now": None, "next": [],
           "early_signals": [], "branches": [], "missing": missing}
    if spec is None:
        gap, message = wm.input_gaps(patient, None, None)
        missing.append(message)
        if gap == "condition":
            # Most new accounts have no condition yet: the map's way forward is telling SuperLine about it.
            doc["start"] = [_chat("chat:start:condition", "说说我的病情",
                                  "说说你现在是什么病、在做什么治疗、从哪天开始，我记下来，路线图就能排出来。",
                                  "用户在路线图上点了「说说我的病情」：路线图还没有病种记录，所以排不出来。用“你”问清楚是什么病、"
                                  "现在的治疗方案和开始日期，一次只问缺的；说清楚后用 condition_record 记下，再用 course_map "
                                  "现查，告诉用户路线图上排出了什么。")]
    elif course is None:
        missing.append("这个病种还没有路线图。")
    goal_rows = []
    if course:
        result = _section(missing, "往后会怎样，暂时算不出来。", current, patient, spec, inputs, now)
        if result:
            doc["now"], gaps = result
            missing.extend(gaps)
            goal_rows = doc["now"]["goal"]
    booked = _section(missing, "预约暂时打不开。", _upcoming_bookings, patient, now.date(), default=[])
    used = set()
    if course:
        stations, gaps, used = _section(missing, "复查日子暂时算不出来。", follow_ups, patient, spec, now, booked,
                                        default=([], [], set()))
        doc["next"].extend(stations)
        missing.extend(gaps)
        signals, gaps = _section(missing, "提醒线暂时算不出来。", early_signals, patient, spec, now, default=([], []))
        doc["early_signals"] = signals
        missing.extend(gaps)
        doc["branches"] = _section(missing, "岔路暂时打不开。", branch_skeletons, patient, spec, goal_rows, now,
                                   default=[])
    doc["next"].extend(_section(missing, "接下来的安排暂时打不开。", plan_stations, patient, now, booked, used,
                                default=[]))
    doc["next"].sort(key=lambda row: (row["date"] or "9999-12-31", row.get("time") or "", row["id"]))
    doc["missing"] = list(dict.fromkeys(missing))
    return doc


async def build(patient: str, *, now: datetime | None = None, lookups: bool = True) -> dict:
    """The whole map. Engine and ledger work runs in a worker thread; the guideline lookups (cached) and the trial
    prescreen (stored screening) fill the branches."""
    now = now or clock.real.now()
    doc = await run_in_threadpool(_core, patient, now)
    if lookups and doc["branches"]:
        try:
            await fill_branches(patient, doc["disease"]["id"], doc["branches"], now)
        except Exception:  # noqa: BLE001 - the stations stand without the options
            log.exception("course map options unavailable")
            for row in doc["branches"]:
                row["missing"].append("可选的做法暂时查不到，过一会儿再看。")
    return doc


def say(doc) -> str:
    first = doc["next"][0] if doc["next"] else None
    if first is None:
        return "路线图上还没有排上的下一站。"
    return f"下一站：{first['title']}，{day_text(first['date'])}。"


def _actions(doc):
    yield from doc.get("start", ())
    for group in ("behind", "next", "early_signals", "branches"):
        for station in doc[group]:
            yield from station.get("actions", ())
    if doc["now"]:
        yield from doc["now"].get("actions", ())


async def act(patient: str, action_id: str) -> dict:
    """Run one action shown on the map: a reminder through the reminder path, or a message into the conversation
    through the inbox (the app shows `speak` and lets the model follow up on the hint)."""
    doc = await build(patient, lookups=False)
    action = next((item for item in _actions(doc) if item["id"] == action_id), None)
    if action is None:
        raise MapError("not_found", "这一站变了，刷新一下再点。")
    if action["kind"] == "reminder":
        args = action["_reminder"]
        result = schedule.reminder(patient, args)
        at = datetime.fromisoformat(result["data"]["at"])
        again = result.get("duplicate") or result["data"].get("status") == "already_set"
        return {"kind": "reminder", "reminder": result["data"],
                "message": f"{'这个提醒已经设过了' if again else '提醒设好了'}：{day_text(at.date())} {at:%H:%M}。"}
    since = clock.real.iso(clock.real.now() - CHAT_REPEAT)
    repeat = db.connect().execute("SELECT id FROM inbox WHERE patient=? AND prompt_hint=? AND created_at>=? LIMIT 1",
                                  (patient, action["_hint"], since)).fetchone()
    message_id = repeat["id"] if repeat else inbox.post(patient, action["_inbox"], action["_speak"], action["_hint"])
    return {"kind": "chat", "message_id": message_id, "message": "发到对话里了，回 SuperLine 看看。"}


async def tool(ctx, args):
    doc = await build(ctx.patient)
    return {"data": public(doc), "say": say(doc), "as_of": clock.real.iso()}


HANDLERS = {"course_map": tool}
