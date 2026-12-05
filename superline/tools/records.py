"""Ledger tools, read-only previews of uploaded reports, and whole reports read from a hospital's own app."""
from datetime import date
import re
import unicodedata

from .. import clock, lab_flags, ledger, points, profile
from ..appapi import lab_items, store, uploads
from ..hospital.capacity import HOSPITAL_NAME

HISTORY = 6


def add(patient, args):
    def operation(conn, effects):
        name = args["point"]
        unit = args.get("unit")
        value = args["value"]
        pair = lab_items.paired_points(name)
        point = name if name in points.ALL else lab_items.point_for(name, unit)
        if pair:
            match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*/\s*([0-9]+(?:\.[0-9]+)?)",
                                 unicodedata.normalize("NFKC", value).strip() if isinstance(value, str) else "")
            if not match:
                raise ledger.RuleError("invalid_value", "血压请按收缩压/舒张压填写，例如 150/95。只有一个值时，请说明是收缩压还是舒张压。")
            if not unit or any(lab_items.unit_divisor(key, unit) != 1 for key in pair):
                raise ledger.RuleError("unit_mismatch", "血压的单位请填写 mmHg。", expected_unit="mmHg")
            entries = dict(zip(pair, map(float, match.groups()), strict=True))
        elif point is None:
            suggestions = lab_items.suggest_points(name, unit, args.get("kind"))
            message = "这个项目在账本里找不到。请核对项目名或使用点位键，也可以用 mem_remember 保存在记忆里。"
            raise ledger.RuleError("invalid_point", message, point=name, suggestions=suggestions)
        else:
            entries = {point: value}

        when = args.get("observed_at")
        day = ledger.observed(when, allow_month=True)[:10]
        vital = bool(pair) or lab_items.MEASUREMENTS.get(point, {}).get("kind") == "vital"
        source = "patient_report" if point in ledger.LAB_POINTS else "checkin" if vital or point in ledger.CHECKIN_POINTS else "doc"
        ref = "tool:" + ledger.request_hash({"operation_id": args["request_id"]}) if source == "patient_report" else None
        reference = args.get("ref_range")
        reference_unit = None
        if reference is not None:
            reference, reference_unit = lab_items.split_reference(reference)
        metadata = {}
        for key, raw in entries.items():
            canonical = points.ALL[key].unit
            divisor = lab_items.unit_divisor(key, unit or canonical)
            if divisor is None:
                raise ledger.RuleError("unit_mismatch", f"{points.ALL[key].name}的单位不匹配，请核对后再记。",
                                       point=key, expected_unit=canonical)
            if reference_unit and lab_items.unit_divisor(key, reference_unit) != divisor:
                raise ledger.RuleError("unit_mismatch", "参考范围的单位与结果不一致，请核对后再记。",
                                       point=key, expected_unit=unit or canonical)
            if key in lab_items.MEASUREMENTS and (divisor != 1 or isinstance(raw, str)):
                converted, reason = lab_items._ledger_value(key, str(raw), unit or canonical or None, day)
                if reason:
                    raise ledger.RuleError("invalid_value", f"{points.ALL[key].name}的值无法记录，请核对后再记。",
                                           point=key, reason=reason)
                entries[key] = converted
            if source == "patient_report" or vital:
                metadata[key] = lab_items.measurement_metadata(key, unit or canonical, reference)
        result = ledger.store_batch(conn, effects, patient, entries, when, source,
                                    source_ref=ref, request_id=args["request_id"], source_text=args.get("source_text"),
                                    lab_metadata=metadata)
        if "facts" in result:
            facts = result["facts"]
            result = {"fact": facts[0], "observed_at": result["observed_at"]}
            if pair:
                result["facts"] = facts
        return ledger.dated_result(result)

    return ledger.write(patient, args["request_id"], "ledger_add", operation, arguments=args)


def query(patient, args):
    point = args.get("point")
    if point is not None and point not in points.ALL and point != "x_age":
        raise ledger.RuleError("invalid_point", "这一项记不了", point=point)
    facts = ledger.patient_facts(patient, point, since=args.get("since"), group=args.get("group"),
                                 limit=args.get("limit", 20))
    return {"data": {"facts": [ledger.display_fact(fact) for fact in facts]}}


def correct(patient, args):
    def operation(conn, effects):
        data = ledger.correct(conn, effects, patient, args)
        if data.get("status") == "withdrawn":
            return {"data": data, "say": "这条备注撤掉了，记录里和以后的回答里都不会再有。"}
        return ledger.dated_result(data)

    return ledger.write(patient, args["request_id"], "ledger_correct", operation, arguments=args)


def timeline(patient, args):
    items = ledger.timeline(patient, args.get("since"), args.get("until"),
                            limit=args.get("limit", 30), as_of=clock.real.now().isoformat())
    for item in items:
        if item["kind"] == "fact" and item["data"].get("observed_precision") == "month":
            item["data"] = ledger.display_fact(item["data"])
            item["at"] = item["data"]["observed_at"]
    return {"data": {"items": items}}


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
                by_day.setdefault(ledger.display_observed(fact)[:10], fact)
    days = sorted(by_day)[-HISTORY:]
    return [{"date": day, "value": by_day[day]["value"], "source_label": by_day[day].get("source_label")}
            for day in days]


def _report_rows(patient, items, day):
    rows, entries = [], {}
    for raw in items:
        name = str(raw.get("name") or "").strip()[:60]
        shown = str(raw.get("value") or "").strip()[:40]
        unit, _ = lab_items.clean_unit(raw.get("unit"))
        point = lab_items.point_for(name, unit) if name else None
        value, comparator, _ = lab_items.split_value(shown) if shown else (None, None, None)
        number, reason = lab_items._ledger_value(point, value or "", unit, day)
        if not name or not shown:
            reason = "missing_name" if not name else "unsupported_value"
        elif comparator:
            reason = "qualified_value"
        elif point in entries:
            reason = "duplicate_item"
        reference, _ = lab_items.split_reference(str(raw.get("ref_range") or "")[:40])
        report_flag = raw.get("flag")
        row = {"name": name, "value": shown, "unit": unit or str(raw.get("unit") or "").strip()[:20],
               "reference": reference, "recorded": reason is None,
               **lab_flags.flag(value, reference, report_flag=report_flag)}
        if report_flag:
            row["report_flag"] = report_flag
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
        status, written, duplicates = "nothing_recorded", 0, 0
        if entries:
            metadata = {row["point"]: {**lab_items.measurement_metadata(row["point"], row["unit"], row["reference"]),
                                      "report_flag": row.get("report_flag")} for row in rows if row["recorded"]}
            result = ledger.store_batch(conn, effects, patient, entries, day, source_kind,
                                        source_ref="report:" + ledger.request_hash({"day": day, "title": title, "entries": entries})[:24],
                                        source_text=f"{hospital} App · {title}"[:200], request_id=args["request_id"],
                                        panel=title, lab_metadata=metadata, skip_existing=True)
            existing = entries.keys() & set(result["skipped"])
            for row in rows:
                if row["recorded"] and row["point"] in existing:
                    row.update(recorded=False, reason="already_recorded")
            duplicates = len(existing)
            written = len(entries) - duplicates
            status = "written" if written else "already_recorded"
        abnormal = [row["name"] for row in rows if row["flag"] and row["flag_source"] == "reference_range"]
        card = store.create_card(patient, "lab.diff", title, {
            "panel": title, "date": day, "items": rows, "source_kind": source_kind, "source_label": hospital,
            "recorded": written, "abnormal": abnormal}, conn=conn)
        skipped = [{"name": row["name"], "reason": row["reason"]} for row in rows if row.get("reason")]
        data = {"status": status, "report_date": day, "hospital": hospital, "recorded": written, "skipped": skipped,
                "items": [{key: row.get(key) for key in ("name", "value", "unit", "reference", "flag", "flag_source", "flag_label", "last", "last_date", "recorded")}
                          | ({"reason": row["reason"]} if "reason" in row else {})
                          for row in rows]}
        when = f"{parsed.month} 月 {parsed.day} 日"
        if status == "already_recorded":
            say = f"{hospital} {when}的这份报告之前记过了（{duplicates} 项）。"
        elif written:
            say = f"{hospital} {when}的报告记下了 {written} 项"
            if duplicates:
                say += f"，{duplicates} 项之前记过"
            if other := len(skipped) - duplicates:
                say += f"，{other} 项没记"
            say += "。"
        else:
            say = "这份报告里没有能记下的项目。"
        return {"data": data, "card": card, "say": say}

    return ledger.write(patient, args["request_id"], "report_import", operation, arguments=args)


HANDLERS = {"report_import": import_report, "ledger_add": add, "ledger_query": query, "ledger_correct": correct,
            "ledger_timeline": timeline, "doc_recognize": recognize}
