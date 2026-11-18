"""Scheduled booking completion and follow-up lab reports."""
import json
import statistics
from datetime import date, datetime, time, timedelta

from .. import clock, ids, ledger, points
from ..appapi import store

PANEL = "术后随访检验"
MARKERS = [
    ("x_tpsa", "总 PSA", "未提供"),
    ("x_testosterone", "睾酮", "未提供"),
    ("x_glucose", "空腹血糖", "3.9–6.1"),
]


def clean_legacy_copy():
    from .. import db

    with db.tx() as conn:
        conn.execute(
            """UPDATE cards SET data_json=json_remove(data_json, '$.simulated')
               WHERE type='lab.diff' AND json_type(data_json, '$.simulated') IS NOT NULL"""
        )
        conn.execute(
            """UPDATE inbox SET prompt_hint=replace(prompt_hint, '模拟随访检验结果已入账', '随访检验结果已入账')
               WHERE kind='lab_result' AND instr(prompt_hint, '模拟随访检验结果已入账') > 0"""
        )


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
        values = [fact["value"] for fact in histories[point]]
        items.append({"point": point, "name": name, "value": value, "unit": points.ALL[point].unit,
                      "reference": reference, "last": values[0] if values else None,
                      "baseline": statistics.median(values) if values else None,
                      "flag": "↑" if point == "x_glucose" and value > 6.1 else ""})
    report_id = booking["id"]
    body = {"id": report_id, "panel": PANEL, "date": booking["date"], "ready_at": due, "items": items}
    conn.execute("INSERT INTO hospital_reports VALUES (?,?,?,?,?)",
                 (report_id, patient, booking["date"], due, json.dumps(body, ensure_ascii=False)))
    event_items = [{key: item[key] for key in ("point", "value", "unit", "flag")} for item in items]
    event_items.append({**event_items[-1], "point": "point_409"})
    first_effect = len(effects)
    result = ledger.store_batch(conn, effects, patient, {item["point"]: item["value"] for item in event_items},
                                observed_at, "lab", source_ref=report_id, source_text="临江医院随访检验",
                                panel=PANEL, event_data=event_items)
    for effect in effects[first_effect:]:
        effect["sim_time"] = due
    card = store.create_card(patient, "lab.diff", "随访检验报告", {"panel": PANEL, "items": items}, conn=conn, at=due)
    hint = "随访检验结果已入账。使用 ledger_query 查询这一份和上次报告，说明观察到的变化，不下诊断。"
    if result.get("status") == "already_recorded":
        hint = "随访检验报告可在临江医院查看。账本当天已有检验记录，请提醒他核对报告和账本。"
    store.enqueue(patient, "lab_result", "随访检验报告出来了，可以在临江医院查看。",
                  hint, card=card, due_at=due, conn=conn)


def settle(conn, effects, now):
    rows = conn.execute(
        "SELECT * FROM bookings WHERE status='booked' AND date<=? ORDER BY date,time,id", (now[:10],),
    ).fetchall()
    for row in rows:
        at = f"{row['date']}T{row['time']}:00+08:00"
        if row["service"] == "lab":
            following = date.fromisoformat(row["date"]) + timedelta(days=1)
            due = clock.iso(datetime.combine(following, time(8), clock.TZ))
            if due <= now:
                _report(conn, effects, row, due)
            else:
                continue
        elif at > now:
            continue
        elif row["service"] == "inject":
            drug = "曲普瑞林，已注射" if row["patient"] == ids.ZHOU else "已完成注射"
            ledger.store_batch(conn, effects, row["patient"], {"x_injection": drug}, at,
                               "medication", source_ref=row["id"])
        conn.execute("UPDATE bookings SET status='attended' WHERE id=?", (row["id"],))
        details = {"type": "attended", "dept": row["dept"], "date": row["date"]}
        extra = {"target": {"type": "doctor", "id": row["dept"]}} if row["service"] == "clinic" else {}
        details["observed_at"] = row["date"]
        effects.append(ledger.patient_event(row["patient"], "visit", details, "临江医院已有一条就诊记录。", **extra))


def list_reports(conn, patient):
    return [json.loads(row[0]) for row in conn.execute(
        "SELECT data_json FROM hospital_reports WHERE patient=? ORDER BY ready_at DESC,id", (patient,))]


def get_report(conn, patient, report_id):
    row = conn.execute("SELECT data_json FROM hospital_reports WHERE patient=? AND id=?",
                       (patient, report_id)).fetchone()
    return json.loads(row[0]) if row else None
