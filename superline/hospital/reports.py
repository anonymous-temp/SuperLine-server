"""Scheduled booking completion and follow-up lab reports."""
import json
import statistics
from datetime import date, datetime, time, timedelta

from .. import clock, ids, ledger, points
from ..appapi import store

PANEL = "术后复查化验"
MARKERS = [
    ("x_tpsa", "总 PSA", "单子上没写"),
    ("x_testosterone", "睾酮", "单子上没写"),
    ("x_glucose", "空腹血糖", "3.9–6.1"),
]


def clean_legacy_copy():
    from .. import db

    with db.tx() as conn:
        conn.execute("""UPDATE facts SET source_kind='sim_hospital'
                        WHERE source_kind IN ('lab','correction') AND EXISTS (
                            SELECT 1 FROM hospital_reports WHERE id=facts.source_ref AND patient=facts.patient)""")
        conn.execute("""UPDATE facts SET source_kind='sim_hospital',status='superseded'
                        WHERE point='x_injection' AND source_kind='medication' AND supersedes IS NULL
                        AND value_json IN ('"曲普瑞林，已注射"', '"已完成注射"') AND EXISTS (
                            SELECT 1 FROM bookings WHERE id=facts.source_ref AND patient=facts.patient
                            AND service='inject' AND status='attended'
                            AND facts.observed_at=bookings.date || 'T' || bookings.time || ':00+08:00')""")
        conn.execute("""UPDATE bookings SET status='pending_confirmation'
                        WHERE service='inject' AND status='attended' AND EXISTS (
                            SELECT 1 FROM facts WHERE source_ref=bookings.id AND patient=bookings.patient
                            AND source_kind='sim_hospital' AND point='x_injection' AND status='superseded')""")
        conn.execute("""UPDATE cards SET data_json=json_set(data_json, '$.source_kind', 'sim_hospital',
                            '$.source_label', '临江医院')
                        WHERE type='lab.diff' AND coalesce(json_extract(data_json, '$.source_label'), '') <> '临江医院'""")
        conn.execute("""UPDATE inbox SET
                            prompt_hint='这是临江医院的复查化验结果。说的时候带上医院名和抽血日期。',
                            speak='临江医院的复查化验结果出来了，跟上次比的情况在下面。'
                        WHERE kind='lab_result' AND card IN (SELECT id FROM cards WHERE type='lab.diff')
                        AND (instr(speak, '模拟')>0 OR instr(prompt_hint, '模拟')>0)""")


def _report(conn, effects, booking, due):
    patient = booking["patient"]
    observed_at = f"{booking['date']}T{booking['time']}:00+08:00"
    since = "2026-08-27" if patient == ids.ZHOU else None
    histories = {point: ledger.facts(patient, point, since=since, until=observed_at, limit=6)
                 for point, _, _ in MARKERS}
    if not histories["x_glucose"]:
        histories["x_glucose"] = ledger.facts(patient, "point_409", since=since, until=observed_at, limit=6)
    number = conn.execute("SELECT count(*) FROM hospital_reports WHERE patient=?", (patient,)).fetchone()[0]
    trend = {
        "x_tpsa": (.03, .03, .04, .03)[number % 4],
        "x_testosterone": (.60, .57, .61, .58)[number % 4],
        "x_glucose": round(6.45 + .12 * min(number, 5), 2),
    }
    items = []
    for point, name, reference in MARKERS:
        value = trend[point]
        comparison = histories[point]
        values = [fact["value"] for fact in comparison]
        items.append({"point": point, "name": name, "value": value, "unit": points.ALL[point].unit,
                      "reference": reference, "last": values[0] if values else None,
                      "last_date": comparison[0]["observed_at"] if comparison else None,
                      "last_source": comparison[0]["source_kind"] if comparison else None,
                      "last_source_label": comparison[0].get("source_label") if comparison else None,
                      "baseline": statistics.median(values) if values else None,
                      "flag": "↑" if point == "x_glucose" and value > 6.1 else ""})
    report_id = booking["id"]
    origin = {"source_kind": "sim_hospital", "source_label": "临江医院"}
    body = {"id": report_id, "panel": PANEL, "date": booking["date"], "ready_at": due, "items": items, **origin}
    conn.execute("INSERT INTO hospital_reports VALUES (?,?,?,?,?)",
                 (report_id, patient, booking["date"], due, json.dumps(body, ensure_ascii=False)))
    event_items = [{key: item[key] for key in ("point", "value", "unit", "flag")} for item in items]
    event_items.append({**event_items[-1], "point": "point_409"})
    result = ledger.store_batch(conn, effects, patient, {item["point"]: item["value"] for item in event_items},
                                observed_at, "sim_hospital", source_ref=report_id, source_text="临江医院随访检验",
                                panel=PANEL, event_data=event_items)
    card = store.create_card(patient, "lab.diff", "复查化验结果", {"panel": PANEL, "items": items, "date": booking["date"], **origin}, conn=conn, at=due)
    hint = "这是临江医院的复查化验结果。说的时候带上医院名和抽血日期。"
    if result.get("status") == "already_recorded":
        hint = "那天已经记过一次化验，请他对一下两边的数是不是一样。"
    store.enqueue(patient, "lab_result", "临江医院的复查化验结果出来了，跟上次比的情况在下面。",
                  hint, card=card, due_at=due, conn=conn)


def settle(conn, effects, now):
    rows = conn.execute(
        "SELECT * FROM bookings WHERE status='booked' AND date<=? ORDER BY date,time,id", (now[:10],),
    ).fetchall()
    for row in rows:
        at = f"{row['date']}T{row['time']}:00+08:00"
        if row["service"] == "lab":
            following = date.fromisoformat(row["date"]) + timedelta(days=1)
            due = clock.real.iso(datetime.combine(following, time(8), clock.TZ))
            if due <= now:
                _report(conn, effects, row, due)
            else:
                continue
        elif at > now:
            continue
        elif row["service"] == "inject":
            conn.execute("UPDATE bookings SET status='pending_confirmation' WHERE id=?", (row["id"],))
            continue
        conn.execute("UPDATE bookings SET status='attended' WHERE id=?", (row["id"],))
        details = {"type": "attended", "dept": row["dept"], "date": row["date"]}
        extra = {"target": {"type": "doctor", "id": row["dept"]}} if row["service"] == "clinic" else {}
        details["observed_at"] = row["date"]
        details["source_kind"] = "sim_hospital"
        effects.append(ledger.patient_event(row["patient"], "visit", details, "临江医院已有一条就诊记录。", **extra))


def _report_data(row):
    return {**json.loads(row[0]), "source_kind": "sim_hospital", "source_label": "临江医院"}


def list_reports(conn, patient):
    return [_report_data(row) for row in conn.execute(
        "SELECT data_json FROM hospital_reports WHERE patient=? ORDER BY ready_at DESC,id", (patient,))]


def get_report(conn, patient, report_id):
    row = conn.execute("SELECT data_json FROM hospital_reports WHERE patient=? AND id=?",
                       (patient, report_id)).fetchone()
    return _report_data(row) if row else None
