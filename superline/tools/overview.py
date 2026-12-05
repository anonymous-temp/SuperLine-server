"""Patient-scoped snapshots and recent trends assembled from local records."""
from datetime import date, datetime, timedelta

from .. import clock, db, ledger, points, profile, wm
from ..appapi.date_context import WEEKDAYS, date_table
from ..hospital import bookings
from ..integrations import trials_catalogue
from ..integrations.memory import opening_from_groups
from . import appointments, care, memory_items, memory_mirror

SCALE_NAMES = {"ICIQ": "ICIQ-SF", "EPIC26": "EPIC-26", "SSRS": "SSRS", "PFMT": "PFMT"}
SCALE_TREND_POINTS = {"ICIQ": "point_631", "EPIC26": "point_643", "SSRS": "point_683", "PFMT": "point_716"}
TRIAL_LABELS = {"eligible": "符合", "ineligible": "不符合", "uncertain": "还说不准"}
DUE_WINDOW_DAYS = 7
TREND_DAYS = 90
# Field names consumed by the original mobile snapshot and trend clients.
LEGACY_READINGS = {"glucose": ("x_glucose", "point_409")}


def snapshot_fields(plan):
    return {**LEGACY_READINGS, **plan.get("snapshot", {})}


def phone_now():
    return clock.real.now()


def _rows(patient, keys, now, *, limit=1, since=None):
    facts = [row for key in keys for row in ledger.patient_facts(patient, key, since=since, now=now, limit=limit)]
    facts.sort(key=lambda row: (row["observed_at"], row["id"]), reverse=True)
    return facts[:limit]


def _reading(fact, *, unit=True):
    item = {"point": fact["point"], "label": points.ALL[fact["point"]].name, "value": fact["value"],
            "date": ledger.display_observed(fact)[:10], "source": fact["source_kind"]}
    if "source_label" in fact:
        item["source_label"] = fact["source_label"]
    if unit and (symbol := points.ALL[fact["point"]].unit):
        item["unit"] = symbol
    return item


def _scale_points():
    return {point for keys in care.SCALES.values() for point in keys}


def reading_points(patient, now):
    """The numeric points this patient actually has values for, newest observation first. Which indicators a
    snapshot shows is derived from his own record, never from a disease list. Questionnaire answers are not readings,
    and a mirrored copy of the same observation (same source, date and value under another point) is shown once."""
    scale = _scale_points()
    rows = db.connect().execute(
        """SELECT point, value_json, observed_at, source_ref, id FROM facts AS f
           WHERE patient=? AND status='active' AND observed_at<=? AND source_kind!='sim'
           AND id=(SELECT id FROM facts WHERE patient=f.patient AND point=f.point AND status='active' AND observed_at<=?
                   AND source_kind!='sim' ORDER BY observed_at DESC, id DESC LIMIT 1)
           ORDER BY observed_at DESC, id DESC""", (patient, now.isoformat(), now.isoformat())).fetchall()
    observed = {(r["point"], r["source_ref"], r["observed_at"], r["value_json"]) for r in rows}
    result = []
    for row in rows:
        info = points.ALL.get(row["point"])
        if info is None or info.kind != "number" or row["point"] in scale:
            continue
        original = ledger.LAB_MIRRORS.get(row["point"])
        if original and (original, row["source_ref"], row["observed_at"], row["value_json"]) in observed:
            continue
        result.append(row["point"])
    return result


def _appointments(patient, today):
    external = [{**row, "service": row["purpose"], "source": "external"}
                for row in appointments.upcoming(patient, today)]
    if not profile.simulated_hospital(patient):
        return external
    rows = db.connect().execute(
        """SELECT service,dept,date,time FROM bookings
            WHERE patient=? AND status='booked' AND date>=?
            ORDER BY date,time,id""", (patient, today.isoformat()),
    ).fetchall()
    simulated = [{"service": bookings.booking_label(row), "date": row["date"], "time": row["time"], "source": "booking"}
                 for row in rows]
    return sorted(simulated + external, key=lambda row: (row["date"], row["time"]))


def _scales(patient, now):
    """The spec's questionnaires, narrowed by the patient's care plan when recorded."""
    return care.planned_scales(patient, now)


def _scales_due(patient, now):
    result = []
    for scale in _scales(patient, now):
        keys = care.SCALES[scale]
        last = next(iter(_rows(patient, keys, now)), None)
        last_day = date.fromisoformat(last["observed_at"][:10]) if last else None
        due = last_day + timedelta(days=care.INTERVALS[scale]) if last_day else None
        if due is None or due <= now.date() + timedelta(days=DUE_WINDOW_DAYS):
            result.append({"name": SCALE_NAMES[scale], "due": due.isoformat() if due else None,
                           "last_done": ledger.display_observed(last)[:10] if last else None,
                           "source": last["source_kind"] if last else None})
    return result


def _checks(patient, now):
    rows = db.connect().execute(
        """SELECT job_id,trial_id,status,started_at,finished_at,
                  CASE WHEN json_valid(result_json) THEN json_extract(result_json, '$.verdict') END AS verdict
             FROM (SELECT *, row_number() OVER (PARTITION BY trial_id ORDER BY started_at DESC,rowid DESC) AS rank
                     FROM trial_runs WHERE patient=? AND coalesce(finished_at,started_at)<=?)
            WHERE rank=1 ORDER BY coalesce(finished_at,started_at) DESC,job_id DESC""",
        (patient, now.isoformat()),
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
        result.append({"trial_id": row["trial_id"], "title": trial.get("title_zh"), "status": status,
                       "label": label, "date": (row["finished_at"] or row["started_at"])[:10]})
    return result


def _memory(patient):
    row = memory_mirror.state(patient)
    if memory_mirror.blocked(row):
        return None
    groups = memory_items.groups(patient, row["snapshot"])
    address = profile.address_as(patient)
    if not any(groups.values()) and not address:
        return None
    result = {"address_as": address}
    for category, key in (("about", "about"), ("habit", "habits"), ("doing", "doing")):
        described = [{"text": line["text"],
                      "date": (line.get("source") or {}).get("date") or (line.get("created_at") or "")[:10] or None}
                     for line in groups.get(category, [])]
        result[key] = described or None
    return result


def _summary(data):
    now = datetime.fromisoformat(data["as_of"]).astimezone(clock.WALL_TZ)
    weekday = WEEKDAYS[now.weekday()]
    context = [f"现在是 {now:%Y-%m-%d %H:%M}（星期{weekday}）。"]
    if now.hour < 5:
        context.append(f"现在是凌晨。用户说的「明天」可能是指天亮后的今天（{now:%m-%d}）；"
                       "要定具体哪天的事，拿不准就先问一句是几号。")
    context.extend(["未来14天日期表", *date_table(now.date()), ""])
    phrases = []
    relation = data.get("kept_for")
    if relation:
        phrases.append(f"这份健康记录是替家人记的，病人是你{relation}，说话的是家属")
    if condition := data.get("condition"):
        if name := condition.get("condition_name"):
            phrases.append(f"你{relation}的病情：{name}" if relation else f"你说的病情：{name}")
        if regimen := condition.get("regimen"):
            started = f"（{condition['started_on']} 开始）" if condition.get("started_on") else ""
            phrases.append(f"当前治疗：{regimen}{started}")
    for item in data["readings"] or ():
        source = f"（{item['source_label']}）" if item.get("source_label") else ""
        phrases.append(f"{item['date']} {item['label']}{source} {item['value']} {item.get('unit', '')}".strip())
    if item := data.get("next_injection"):
        drug = f"（{item['drug']}）" if item["drug"] else ""
        label = "已约打针" if item["source"] == "booking" else "按间隔推算的打针日期"
        phrases.append(f"{label} {item['date']}{drug}")
    for item in data["scales_due"] or ():
        when = f"{item['due']} 到期" if item["due"] else "到期日还说不准"
        last = f"上次填 {item['last_done']}" if item["last_done"] else "暂无填写记录"
        phrases.append(f"{item['name']} 问卷 {when}（{last}）")
    for item in data["bookings"] or ():
        place = f" {item['place']}" if item.get("place") else ""
        phrases.append(f"已约{item['service']} {item['date']} {item['time']}{place}")
    for item in data["trial_checks"] or ():
        phrases.append(f"{item['date']} {item['trial_id']} {item['label'] or '已核对'}")
    if memory := data["memory"]:
        if memory["address_as"]:
            phrases.append(f"称呼 {memory['address_as']}")
        for line in memory["habits"] or ():
            when = f"（{line['date']}）" if line["date"] else ""
            phrases.append(f"已记习惯 {line['text']}{when}")
        for line in memory["doing"] or ():
            when = f"（{line['date']}）" if line["date"] else ""
            phrases.append(f"在办 {line['text']}{when}")
    if not phrases:
        phrases.append("暂时没有可用的近况记录")
    return "\n".join(context) + "。".join(phrases) + "。"


def patient_snapshot(patient, *, now=None):
    now = (now or phone_now()).astimezone(clock.WALL_TZ)
    data = {"as_of": clock.iso(now),
            "readings": [_reading(_rows(patient, (point,), now)[0]) for point in reading_points(patient, now)] or None}
    readings = data["readings"] or ()
    plan = wm.care_plan(patient)
    if relation := profile.kept_for(patient):
        data["kept_for"] = relation
    if condition := profile.value(patient, "condition"):
        spec_id = condition["spec_id"]
        if spec_id != "other" and "condition_name" not in condition:
            condition["condition_name"] = wm.specs.get(spec_id).raw["name"]["zh"]
        data["condition"] = condition
    for key, aliases in snapshot_fields(plan).items():
        data[key] = next((item for item in readings if item["point"] in aliases), None)
    if plan.get("next_injection"):
        data["next_injection"] = bookings.next_injection(patient, now=now)
    data.update(scales_due=_scales_due(patient, now) or None,
                bookings=_appointments(patient, now.date()) or None,
                trial_checks=_checks(patient, now) or None,
                memory=_memory(patient))
    data["text"] = _summary(data)
    return data


def _scale_trends(patient, now, since):
    trends = {}
    for name in _scales(patient, now):
        point = SCALE_TREND_POINTS[name]
        rows = _rows(patient, (point,), now, limit=2, since=since)
        trends[name] = [{"point": point, **_reading(row)} for row in rows] or None
    return trends


def _reminders(patient, now):
    horizon = clock.iso(now + timedelta(days=DUE_WINDOW_DAYS))
    rows = db.connect().execute(
        """SELECT at,text FROM reminders WHERE patient=? AND fired_at IS NULL AND at<=?
           ORDER BY at,id""", (patient, horizon),
    )
    return [{"at": row["at"], "text": row["text"], "source": "reminder"} for row in rows]


def health_overview(patient, *, now=None):
    now = now or phone_now()
    snapshot = patient_snapshot(patient, now=now)
    since = (now.date() - timedelta(days=TREND_DAYS)).isoformat()
    # The last three values of every reading in the snapshot, within the trend window.
    trends = {"readings": {item["point"]: [_reading(row) for row in _rows(patient, (item["point"],), now, limit=3, since=since)]
                           for item in snapshot["readings"] or ()} or None,
              "scales": _scale_trends(patient, now, since)}
    series = trends["readings"] or {}
    for key, aliases in snapshot_fields(wm.care_plan(patient)).items():
        values = [item for point in aliases for item in series.get(point, ())]
        trends[key] = sorted(values, key=lambda item: item["date"], reverse=True)[:3] or None
    # Every symptom he reported in the window; whether one is a side effect is the model's reading, not a word list.
    trends["symptoms"] = [_reading(row, unit=False)
                          for row in ledger.patient_facts(patient, "x_symptom", since=since, now=now)] or None
    due = {key: snapshot[key] for key in ("scales_due", "next_injection", "bookings") if key in snapshot}
    due["reminders"] = _reminders(patient, now) or None
    return {"snapshot": snapshot, "due": due, "trends": trends}


def _snapshot(patient, args):
    result = patient_snapshot(patient)
    return {"data": result, "as_of": result["as_of"]}


def _overview(patient, args):
    result = health_overview(patient)
    return {"data": result, "as_of": result["snapshot"]["as_of"]}


HANDLERS = {"patient_snapshot": _snapshot, "health_overview": _overview}
