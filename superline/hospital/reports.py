"""Scheduled booking completion and follow-up lab reports."""
import json
import statistics
from datetime import date, datetime, time, timedelta

from .. import clock, ledger, points
from ..appapi import store
from . import capacity

PANEL = "复查化验"
REFERENCE = "单子上没写"


def _markers(conn, patient, until):
    """The lab points this patient already has numeric history for, newest first: the simulated follow-up panel
    re-reports what his own record tracks instead of a fixed disease panel."""
    rows = conn.execute(
        """SELECT point, max(observed_at) AS last FROM facts WHERE patient=? AND status='active' AND observed_at<=?
           AND source_kind!='sim' GROUP BY point ORDER BY last DESC, point""", (patient, until)).fetchall()
    return [row["point"] for row in rows if row["point"] in points.ALL and points.ALL[row["point"]].group == "labs"
            and points.ALL[row["point"]].kind == "number"]


def clean_legacy_copy():
    from .. import db

    hospital = capacity.HOSPITAL_NAME
    with db.tx() as conn:
        conn.execute("""UPDATE facts SET source_kind='sim_hospital'
                        WHERE source_kind IN ('lab','correction') AND EXISTS (
                            SELECT 1 FROM hospital_reports WHERE id=facts.source_ref AND patient=facts.patient)""")
        conn.execute("""UPDATE facts SET source_kind='sim_hospital',status='superseded'
                        WHERE point='x_injection' AND source_kind='medication' AND supersedes IS NULL
                        AND value_json IN (SELECT json_quote(value) FROM json_each(?)) AND EXISTS (
                            SELECT 1 FROM bookings WHERE id=facts.source_ref AND patient=facts.patient
                            AND service='inject' AND status='attended'
                            AND facts.observed_at=bookings.date || 'T' || bookings.time || ':00+08:00')""",
                     (json.dumps(capacity.DIRECTORY["legacy_injection_receipts"], ensure_ascii=False),))
        conn.execute("""UPDATE bookings SET status='pending_confirmation'
                        WHERE service='inject' AND status='attended' AND EXISTS (
                            SELECT 1 FROM facts WHERE source_ref=bookings.id AND patient=bookings.patient
                            AND source_kind='sim_hospital' AND point='x_injection' AND status='superseded')""")
        conn.execute("""UPDATE cards SET data_json=json_set(data_json, '$.source_kind', 'sim_hospital',
                            '$.source_label', ?)
                        WHERE type='lab.diff' AND id IN (SELECT card FROM inbox WHERE kind='lab_result')
                          AND coalesce(json_extract(data_json, '$.source_label'), '') <> ?""", (hospital, hospital))
        conn.execute("""UPDATE inbox SET
                            prompt_hint=?, speak=?
                        WHERE kind='lab_result' AND card IN (SELECT id FROM cards WHERE type='lab.diff')
                        AND (instr(speak, '模拟')>0 OR instr(prompt_hint, '模拟')>0)""",
                     (f"这是{hospital}的复查化验结果。说的时候带上医院名和抽血日期。",
                      f"{hospital}的复查化验结果出来了，跟上次比的情况在下面。"))


def _report(conn, effects, booking, due):
    patient = booking["patient"]
    observed_at = f"{booking['date']}T{booking['time']}:00+08:00"
    items = []
    for point in _markers(conn, patient, observed_at):
        comparison = ledger.facts(patient, point, until=observed_at, limit=6)
        values = [fact["value"] for fact in comparison if isinstance(fact["value"], (int, float))]
        if not values:
            continue
        # The simulated hospital re-measures the patient's own latest value; it never invents a new trend.
        items.append({"point": point, "name": points.ALL[point].name, "value": values[0], "unit": points.ALL[point].unit,
                      "reference": REFERENCE, "last": values[0], "last_date": ledger.display_observed(comparison[0]),
                      "last_source": comparison[0]["source_kind"],
                      "last_source_label": comparison[0].get("source_label"),
                      "baseline": statistics.median(values), "flag": ""})
    report_id = booking["id"]
    origin = {"source_kind": "sim_hospital", "source_label": capacity.HOSPITAL_NAME}
    body = {"id": report_id, "panel": PANEL, "date": booking["date"], "ready_at": due, "items": items, **origin}
    conn.execute("INSERT INTO hospital_reports VALUES (?,?,?,?,?)",
                 (report_id, patient, booking["date"], due, json.dumps(body, ensure_ascii=False)))
    if not items:
        return
    event_items = [{key: item[key] for key in ("point", "value", "unit", "flag")} for item in items]
    result = ledger.store_batch(conn, effects, patient, {item["point"]: item["value"] for item in event_items},
                                observed_at, "sim_hospital", source_ref=report_id, source_text=f"{capacity.HOSPITAL_NAME}随访检验",
                                panel=PANEL, event_data=event_items)
    card = store.create_card(patient, "lab.diff", "复查化验结果", {"panel": PANEL, "items": items, "date": booking["date"], **origin}, conn=conn, at=due)
    hint = f"这是{capacity.HOSPITAL_NAME}的复查化验结果。说的时候带上医院名和抽血日期。"
    if result.get("status") == "already_recorded":
        hint = "那天已经记过一次化验，请本人对一下两边的数是不是一样。"
    store.enqueue(patient, "lab_result", f"{capacity.HOSPITAL_NAME}的复查化验结果出来了，跟上次比的情况在下面。",
                  hint, card=card, due_at=due, conn=conn)


def settle(conn, effects, now):
    rows = conn.execute(
        """SELECT bookings.* FROM bookings JOIN patient_profile USING(patient)
           WHERE status='booked' AND date<=? AND key='simulated_hospital' AND value_json='true'
           ORDER BY date,time,id""", (now[:10],),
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
        department = capacity.doctor_department(row["dept"]) if capacity.is_clinic(row["service"]) else None
        name = capacity.DEPARTMENTS[department]["name"] if department else row["dept"]
        details = {"type": "attended", "dept": name, "date": row["date"]}
        extra = {"target": {"type": "doctor", "id": row["dept"]}} if department else {}
        details["observed_at"] = row["date"]
        details["source_kind"] = "sim_hospital"
        effects.append(ledger.patient_event(row["patient"], "visit", details, f"{capacity.HOSPITAL_NAME}已有一条就诊记录。", **extra))


def _report_data(row):
    return {**json.loads(row[0]), "source_kind": "sim_hospital", "source_label": capacity.HOSPITAL_NAME}


def list_reports(conn, patient):
    return [_report_data(row) for row in conn.execute(
        "SELECT data_json FROM hospital_reports WHERE patient=? ORDER BY ready_at DESC,id", (patient,))]


def get_report(conn, patient, report_id):
    row = conn.execute("SELECT data_json FROM hospital_reports WHERE patient=? AND id=?",
                       (patient, report_id)).fetchone()
    return _report_data(row) if row else None
