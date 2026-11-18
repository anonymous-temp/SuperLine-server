"""Ledger tools, including report extraction and commit."""
from .. import ledger, points
from ..appapi import uploads
from .care import CHECKIN


def add(patient, args):
    def operation(conn, effects):
        point = args["point"]
        source = "checkin" if point in CHECKIN.values() else "doc"
        result = ledger.store_batch(conn, effects, patient, {point: args["value"]}, args.get("observed_at"),
                                    source, request_id=args["request_id"], source_text=args.get("source_text"))
        return {"data": {"fact": result["facts"][0]} if "facts" in result else result}

    return ledger.write(patient, args["request_id"], "ledger_add", operation)


def query(patient, args):
    point = args.get("point")
    if point is not None and point not in points.ALL and point != "x_age":
        raise ledger.RuleError("invalid_point", "找不到这个点位", point=point)
    return {"data": {"facts": ledger.facts(patient, point, since=args.get("since"), group=args.get("group"),
                                           limit=args.get("limit", 20))}}


def correct(patient, args):
    return ledger.write(patient, args["request_id"], "ledger_correct",
                        lambda conn, effects: {"data": ledger.correct(conn, effects, patient, args)})


def timeline(patient, args):
    return {"data": {"items": ledger.timeline(patient, args.get("since"), args.get("until"),
                                              limit=args.get("limit", 30))}}


def recognize(patient, args):
    def operation(conn, effects):
        doc_id = args["doc_id"]
        candidates = uploads.recognize(patient, doc_id)
        data = {"doc_id": doc_id, "candidates": candidates, "committed": False}
        if args.get("commit", False):
            when = candidates[0]["observed_at"]
            if when is None:
                raise ledger.RuleError("invalid_argument", "报告没有可核对的采样日期，请核对后再入账")
            entries = {item["point"]: item["value"] for item in candidates}
            result = ledger.store_batch(conn, effects, patient, entries, when, "lab", source_ref=doc_id,
                                        source_text="上传检验报告", request_id=args["request_id"])
            data.update(committed=True, recorded=result["recorded"])
        return {"data": data}

    return ledger.write(patient, args["request_id"], "doc_recognize", operation)


HANDLERS = {"ledger_add": add, "ledger_query": query, "ledger_correct": correct,
            "ledger_timeline": timeline, "doc_recognize": recognize}
