"""Patient-scoped snapshots and recent trends assembled from local records."""
import json
from datetime import date, datetime, timedelta

from .. import clock, db, ledger, points
from ..appapi.date_context import WEEKDAYS, date_table
from ..hospital import bookings
from ..integrations import trials_catalogue
from ..integrations.memory import opening_from_groups
from ..medical.profiles import profile
from . import care, memory_items, memory_mirror

INDICATORS = {"pads": ("x_pads", "point_639"), "psa": ("x_tpsa",), "testosterone": ("x_testosterone",),
              "glucose": ("x_glucose", "point_409")}
SCALE_NAMES = {"ICIQ": "ICIQ-SF", "EPIC26": "EPIC-26", "SSRS": "SSRS", "PFMT": "PFMT"}
SCALE_TREND_POINTS = {"ICIQ": "point_631", "EPIC26": "point_643", "SSRS": "point_683", "PFMT": "point_716"}
BOOKING_NAMES = {"lab": "抽血", "clinic": "复诊", "inject": "打针"}
TRIAL_LABELS = {"eligible": "符合", "ineligible": "不符合", "uncertain": "还说不准"}
SIDE_EFFECT_CONTEXT = ("副作用", "不良反应", "用药后", "服药后", "吃药后", "打针后", "注射后", "服用后")
MCP_DATA_LIMIT = 3200
DUE_WINDOW_DAYS = 7


def phone_now():
    return clock.real.now()


def _compact(value, maximum=80):
    if isinstance(value, str) and len(value) > maximum:
        return value[:maximum - 1] + "…"
    return value


def _rows(patient, keys, now, *, limit=1, since=None):
    facts = [row for key in keys for row in ledger.patient_facts(patient, key, since=since, now=now, limit=limit)]
    facts.sort(key=lambda row: (row["observed_at"], row["id"]), reverse=True)
    if keys == INDICATORS["glucose"]:
        unique = {}
        for row in facts:
            identity = (row["source_ref"], row["observed_at"], row["value"]) if row["source_ref"] else row["id"]
            unique.setdefault(identity, row)
        facts = list(unique.values())
    return facts[:limit]


def _reading(fact, *, unit=True):
    item = {"value": _compact(fact["value"]), "date": fact["observed_at"][:10], "source": fact["source_kind"]}
    if "source_label" in fact:
        item["source_label"] = fact["source_label"]
    if unit and (symbol := points.ALL[fact["point"]].unit):
        item["unit"] = symbol
    return item


def _appointments(patient, today, maximum):
    rows = db.connect().execute(
        """SELECT service,date,time FROM bookings
            WHERE patient=? AND status='booked' AND date>=?
            ORDER BY date,time,id LIMIT ?""", (patient, today.isoformat(), maximum),
    ).fetchall()
    return [{**dict(row), "service": BOOKING_NAMES.get(row["service"], row["service"]), "source": "booking"} for row in rows]


def _scales_due(patient, now):
    result = []
    for scale, keys in care.SCALES.items():
        last = next(iter(_rows(patient, keys, now)), None)
        last_day = date.fromisoformat(last["observed_at"][:10]) if last else None
        due = last_day + timedelta(days=care.INTERVALS[scale]) if last_day else None
        if due is None or due <= now.date() + timedelta(days=DUE_WINDOW_DAYS):
            result.append({"name": SCALE_NAMES[scale], "due": due.isoformat() if due else None,
                           "last_done": last_day.isoformat() if last_day else None,
                           "source": last["source_kind"] if last else None})
    return result


def _checks(patient, now, maximum):
    rows = db.connect().execute(
        """SELECT job_id,trial_id,status,started_at,finished_at,
                  CASE WHEN json_valid(result_json) THEN json_extract(result_json, '$.verdict') END AS verdict
             FROM (SELECT *, row_number() OVER (PARTITION BY trial_id ORDER BY started_at DESC,rowid DESC) AS rank
                     FROM trial_runs WHERE patient=? AND coalesce(finished_at,started_at)<=?)
            WHERE rank=1 ORDER BY coalesce(finished_at,started_at) DESC,job_id DESC LIMIT ?""",
        (patient, now.isoformat(), maximum),
    )
    from ..integrations import matching
    from .trials import _current
    result = []
    for row in rows:
        trial = trials_catalogue.get(row["trial_id"]) or {}
        status = "running" if row["status"] == "queued" else row["status"]
        label = {"running": "核对中", "failed": "这次没核对完"}.get(status)
        if status == "done":
            label = TRIAL_LABELS.get(row["verdict"])
            if not _current(matching.JobStore().get(row["job_id"]), trial=trial):
                status, label = "historical", f"以前核对过（旧资料）（{label or '已完成'}）"
        result.append({"trial_id": row["trial_id"], "title": _compact(trial.get("title_zh"), 64), "status": status,
                       "label": label, "date": (row["finished_at"] or row["started_at"])[:10]})
    return result


def _memory(patient, maximum):
    row = memory_mirror.state(patient)
    if memory_mirror.blocked(row):
        return None
    groups = memory_items.groups(patient, row["snapshot"])
    if not any(groups.values()):
        return None
    address = opening_from_groups(groups)["address_as"]
    result = {"address_as": address, "address_date": None}
    for category, key in (("about", "about"), ("habit", "habits"), ("doing", "doing")):
        lines = groups.get(category, [])
        described = []
        for line in lines:
            when = (line.get("source") or {}).get("date") or (line.get("created_at") or "")[:10] or None
            if (address and result["address_date"] is None and address in line["text"]
                    and opening_from_groups({category: [line]})["address_as"] == address):
                result["address_date"] = when
            if len(described) < maximum:
                described.append({"text": _compact(line["text"], 48), "date": when})
        result[key] = described or None
    return result


def _summary(data, maximum=600):
    now = datetime.fromisoformat(data["as_of"]).astimezone(clock.WALL_TZ)
    weekday = WEEKDAYS[now.weekday()]
    context = "\n".join([f"现在是 {now:%Y-%m-%d %H:%M}（星期{weekday}）。", "未来14天日期表",
                         *date_table(now.date()), ""])
    phrases = []
    for key, label in data.get("_labels", {}).items():
        if item := data.get(key):
            source = f"（{item['source_label']}）" if item.get("source_label") else ""
            phrases.append(f"{item['date']} {label}{source} {item['value']} {item.get('unit', '')}".strip())
    if item := data["next_injection"]:
        drug = f"（{item['drug']}）" if item["drug"] else ""
        label = "已约打针" if item["source"] == "booking" else "按间隔估的打针日期"
        phrases.append(f"{label} {item['date']}{drug}")
    for item in data["scales_due"] or ():
        when = f"{item['due']} 到期" if item["due"] else "到期日还说不准"
        last = f"上次填 {item['last_done']}" if item["last_done"] else "暂无填写记录"
        phrases.append(f"{item['name']} 问卷 {when}（{last}）")
    for item in data["bookings"] or ():
        phrases.append(f"已约{item['service']} {item['date']} {item['time']}")
    for item in data["trial_checks"] or ():
        phrases.append(f"{item['date']} {item['trial_id']} {item['label'] or '已核对'}")
    if memory := data["memory"]:
        if memory["address_as"]:
            when = f"（{memory['address_date']}）" if memory["address_date"] else ""
            phrases.append(f"称呼 {memory['address_as']}{when}")
        for line in (memory["habits"] or [])[:2]:
            when = f"（{line['date']}）" if line["date"] else ""
            phrases.append(f"已记习惯 {line['text']}{when}")
        if memory["doing"]:
            line = memory["doing"][0]
            when = f"（{line['date']}）" if line["date"] else ""
            phrases.append(f"在办 {line['text']}{when}")
    if not phrases:
        phrases.append("暂时没有可用的近况记录")
    return context + _compact("。".join(phrases) + "。", maximum - len(context))


def patient_snapshot(patient, *, now=None):
    now = (now or phone_now()).astimezone(clock.WALL_TZ)
    data = {"as_of": clock.iso(now)}
    who = profile(patient)
    for name, keys in who.indicators.items():
        facts = _rows(patient, keys, now)
        data[name] = _reading(facts[0]) if facts else None
    data.update(next_injection=bookings.next_injection(patient, now=now),
                scales_due=(_scales_due(patient, now) or None) if who.scales else None,
                bookings=_appointments(patient, now.date(), 3) or None,
                trial_checks=_checks(patient, now, 3) or None,
                memory=_memory(patient, 2))
    data["text"] = _summary({**data, "_labels": who.labels})
    return data


def _scale_trends(patient, now, since):
    trends = {}
    for name, point in SCALE_TREND_POINTS.items():
        rows = _rows(patient, (point,), now, limit=2, since=since)
        trends[name] = [{"point": point, **_reading(row)} for row in rows] or None
    return trends


def _reminders(patient, now):
    horizon = clock.iso(now + timedelta(days=DUE_WINDOW_DAYS))
    rows = db.connect().execute(
        """SELECT at,text FROM reminders WHERE patient=? AND fired_at IS NULL AND at<=?
           ORDER BY at,id LIMIT 3""", (patient, horizon),
    )
    return [{"at": row["at"], "text": _compact(row["text"], 48), "source": "reminder"} for row in rows]


def health_overview(patient, *, now=None):
    now = now or phone_now()
    snapshot = patient_snapshot(patient, now=now)
    since = (now.date() - timedelta(days=90)).isoformat()
    who = profile(patient)
    trends = {name: [_reading(row) for row in _rows(patient, keys, now, limit=3, since=since)] or None
              for name, keys in who.indicators.items()}
    trends["scales"] = _scale_trends(patient, now, since) if who.scales else {}
    symptoms = ledger.patient_facts(patient, "x_symptom", since=since, now=now)
    trends["side_effects"] = [
        _reading(row, unit=False) for row in symptoms
        if any(term in row["value"] for term in SIDE_EFFECT_CONTEXT)
    ][:3] or None
    due = {key: snapshot[key] for key in ("scales_due", "next_injection", "bookings")}
    due["reminders"] = _reminders(patient, now) or None
    return {"snapshot": snapshot, "due": due, "trends": trends}


def _fit_overview(data):
    """Keep every section and each available series inside the MCP result budget."""
    snapshot, trends = data["snapshot"], data["trends"]
    memory = snapshot["memory"] or {}
    series = [snapshot["trial_checks"], snapshot["bookings"], data["due"]["reminders"], *trends["scales"].values(),
              *(value for key, value in trends.items() if key != "scales"),
              *(memory.get(key) for key in ("about", "habits", "doing"))]

    def size():
        return len(json.dumps(data, ensure_ascii=False, separators=(",", ":")))

    while size() > MCP_DATA_LIMIT:
        longest = max((rows for rows in series if rows and len(rows) > 1), key=len, default=None)
        if longest is None:
            snapshot["text"] = _summary(snapshot, maximum=250)
            break
        longest.pop()
        snapshot["text"] = _summary(snapshot)


def _snapshot(patient, args):
    result = patient_snapshot(patient)
    return {"data": result, "as_of": result["as_of"]}


def _overview(patient, args):
    result = health_overview(patient)
    _fit_overview(result)
    return {"data": result, "as_of": result["snapshot"]["as_of"]}


HANDLERS = {"patient_snapshot": _snapshot, "health_overview": _overview}
