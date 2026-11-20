"""Ledger tools and read-only previews of uploaded reports."""
from .. import clock, ledger, points
from ..appapi import uploads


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
        raise ledger.RuleError("invalid_point", "找不到这个点位", point=point)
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


HANDLERS = {"ledger_add": add, "ledger_query": query, "ledger_correct": correct,
            "ledger_timeline": timeline, "doc_recognize": recognize}
