"""Ledger tools, read-only previews of uploaded reports, and whole reports read from a hospital's own app."""
from datetime import date

from .. import clock, ledger, points, profile
from ..appapi import lab_items, store, uploads
from ..hospital.capacity import HOSPITAL_NAME

FLAGS = {"↑": "↑", "↓": "↓", "H": "↑", "L": "↓", "高": "↑", "低": "↓", "偏高": "↑", "偏低": "↓"}
HISTORY = 6


def add(patient, args):
    def operation(conn, effects):
        point = args["point"]
        source = "patient_report" if point in ledger.LAB_POINTS else "checkin" if point in ledger.CHECKIN_POINTS else "doc"
        when = ledger.observation_date(args.get("observed_at"), args.get("source_text"))
        ref = "tool:" + ledger.request_hash({"operation_id": args["request_id"]}) if source == "patient_report" else None
        result = ledger.store_batch(conn, effects, patient, {point: args["value"]}, when, source,
                                    source_ref=ref, request_id=args["request_id"], source_text=args.get("source_text"))
        if "facts" in result:
            result = {"fact": result["facts"][0], "observed_at": result["observed_at"]}
        return ledger.dated_result(result)

    return ledger.write(patient, args["request_id"], "ledger_add", operation, arguments=args)


def query(patient, args):
    point = args.get("point")
    if point is not None and point not in points.ALL and point != "x_age":
        raise ledger.RuleError("invalid_point", "这一项记不了", point=point)
    return {"data": {"facts": ledger.patient_facts(patient, point, since=args.get("since"), group=args.get("group"),
                                           limit=args.get("limit", 20))}}


def correct(patient, args):
    return ledger.write(patient, args["request_id"], "ledger_correct",
                        lambda conn, effects: ledger.dated_result(ledger.correct(conn, effects, patient, args)),
                        arguments=args)


def timeline(patient, args):
    return {"data": {"items": ledger.timeline(patient, args.get("since"), args.get("until"),
                                              limit=args.get("limit", 30), as_of=clock.real.now().isoformat())}}


def recognize(patient, args):
    return uploads.preview(patient, args["doc_id"])


def _history(patient, point, before):
    """Earlier values of one point, oldest first, one per day; fasting glucose also lives in the portrait point."""
    keys = ("x_glucose", "point_409") if point == "x_glucose" else (point,)
    by_day = {}
    for key in keys:
        for fact in ledger.facts(patient, key, until=before, limit=HISTORY * 2):
            day = fact["observed_at"][:10]
            if day < before and isinstance(fact["value"], (int, float)):
                by_day.setdefault(day, fact)
    days = sorted(by_day)[-HISTORY:]
    return [{"date": day, "value": by_day[day]["value"], "source_label": by_day[day].get("source_label")}
            for day in days]


def _unit(raw, point):
    """The report's unit. Counts written as ×10⁹/L, 10^9/L or ×10^9/L are the point's own unit."""
    unit, _ = lab_items.clean_unit(raw)
    canonical = points.ALL[point].unit if point else ""
    if unit and lab_items._normalized(unit) == lab_items._normalized(canonical):
        return unit
    if canonical and raw and lab_items.unit_key(raw) == lab_items.unit_key(canonical):
        return canonical
    return unit or (str(raw).strip()[:20] if raw else None)


def _report_rows(patient, items, day):
    rows, entries = [], {}
    for raw in items:
        name = str(raw.get("name") or "").strip()[:60]
        shown = str(raw.get("value") or "").strip()[:40]
        point = lab_items.point_for(name) if name else None
        unit = _unit(raw.get("unit"), point)
        value, comparator, _ = lab_items.split_value(shown) if shown else (None, None, None)
        number, reason = lab_items._ledger_value(point, value or "", unit, day)
        if not name or not shown:
            reason = "missing_name" if not name else "unsupported_value"
        elif comparator:
            reason = "qualified_value"
        elif point in entries:
            reason = "duplicate_item"
        row = {"name": name, "value": shown, "unit": unit or str(raw.get("unit") or "").strip()[:20],
               "reference": str(raw.get("ref_range") or "").strip()[:40], "flag": FLAGS.get(str(raw.get("flag") or "").strip(), ""),
               "recorded": reason is None}
        if point is not None:
            row["point"] = point
            history = _history(patient, point, day)
            row["history"] = history
            row["last"] = history[-1]["value"] if history else None
            row["last_date"] = history[-1]["date"] if history else None
        if reason is not None:
            row["reason"] = reason
        else:
            entries[point] = number
        rows.append(row)
    return rows, entries


def import_report(patient, args):
    """Record one whole report read from the hospital's own app and answer with a card that compares each item."""
    day = args["report_date"]
    try:
        parsed = date.fromisoformat(day)
    except ValueError as exc:
        raise ledger.RuleError("invalid_argument", "报告日期格式有误") from exc
    if parsed > clock.real.today():
        raise ledger.RuleError("invalid_argument", "报告日期在今天之后")
    hospital = args["hospital"].strip()[:30] or "医院"
    title = args.get("title", "").strip()[:60] or "检验报告"
    source_kind = "sim_hospital" if (
        hospital == HOSPITAL_NAME and profile.simulated_hospital(patient)
    ) else "lab"

    def operation(conn, effects):
        care = args.get("care_team")
        if care is not None:
            ledger.validate("x_care_team", care)
            ref = "report-care:" + ledger.request_hash({"hospital": hospital, "day": day, "care_team": care})[:24]
            if not conn.execute("SELECT 1 FROM facts WHERE patient=? AND point='x_care_team' AND source_ref=?",
                                (patient, ref)).fetchone():
                ledger.store_batch(conn, effects, patient, {"x_care_team": care}, day, "doc", source_ref=ref,
                                   source_text=f"{hospital} App · {title}")
        rows, entries = _report_rows(patient, args["items"], day)
        status, written = "written", 0
        marks = ",".join("?" for _ in entries)
        earlier = entries and conn.execute(
            f"""SELECT 1 FROM facts WHERE patient=? AND substr(observed_at,1,10)=? AND status='active'
                AND source_kind IN ('sim_hospital','lab','doc') AND point IN ({marks}) LIMIT 1""",
            (patient, day, *entries)).fetchone()
        if earlier:
            status = "already_recorded"
            for row in rows:
                row["recorded"] = False
                row.setdefault("reason", "already_recorded")
        elif entries:
            event_items = [{"point": row["point"], "value": entries[row["point"]], "unit": points.ALL[row["point"]].unit,
                            "flag": row["flag"]} for row in rows if row["recorded"]]
            result = ledger.store_batch(conn, effects, patient, entries, day, source_kind,
                                        source_ref="report:" + ledger.request_hash({"day": day, "title": title, "entries": entries})[:24],
                                        source_text=f"{hospital} App · {title}"[:200], request_id=args["request_id"],
                                        panel=title, event_data=event_items)
            if result.get("status") == "already_recorded":
                status = "already_recorded"
                for row in rows:
                    row["recorded"] = False
                    row.setdefault("reason", "already_recorded")
            else:
                written = len(entries)
        else:
            status = "nothing_recorded"
        abnormal = [row["name"] for row in rows if row["flag"]]
        card = store.create_card(patient, "lab.diff", title, {
            "panel": title, "date": day, "items": rows, "source_kind": source_kind, "source_label": hospital,
            "recorded": written, "abnormal": abnormal}, conn=conn)
        skipped = [{"name": row["name"], "reason": row["reason"]} for row in rows if row.get("reason")]
        data = {"status": status, "report_date": day, "hospital": hospital, "recorded": written, "skipped": skipped,
                "items": [{key: row.get(key) for key in ("name", "value", "unit", "reference", "flag", "last", "last_date")}
                          for row in rows]}
        when = f"{parsed.month} 月 {parsed.day} 日"
        if status == "already_recorded":
            say = f"{hospital} {when}的这份报告之前记过了。"
        elif written:
            say = f"{hospital} {when}的报告记下了 {written} 项" + (f"，{len(skipped)} 项没记" if skipped else "") + "。"
        else:
            say = "这份报告里没有能记下的项目。"
        return {"data": data, "card": card, "say": say}

    return ledger.write(patient, args["request_id"], "report_import", operation, arguments=args)


HANDLERS = {"report_import": import_report, "ledger_add": add, "ledger_query": query, "ledger_correct": correct,
            "ledger_timeline": timeline, "doc_recognize": recognize}
