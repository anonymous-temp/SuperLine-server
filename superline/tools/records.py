"""Ledger tools, including report extraction and commit."""
from .. import ledger, points
from ..appapi import uploads


def add(patient, args):
    def operation(conn, effects):
        point = args["point"]
        source = "lab" if point in ledger.LAB_POINTS else "checkin" if point in ledger.CHECKIN_POINTS else "doc"
        when = ledger.observation_date(args.get("observed_at"), args.get("source_text"))
        ref = "tool:" + ledger.request_hash({"operation_id": args["request_id"]}) if source == "lab" else None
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
    return {"data": {"facts": ledger.facts(patient, point, since=args.get("since"), group=args.get("group"),
                                           limit=args.get("limit", 20))}}


def correct(patient, args):
    return ledger.write(patient, args["request_id"], "ledger_correct",
                        lambda conn, effects: ledger.dated_result(ledger.correct(conn, effects, patient, args)),
                        arguments=args)


def timeline(patient, args):
    return {"data": {"items": ledger.timeline(patient, args.get("since"), args.get("until"),
                                              limit=args.get("limit", 30))}}


def recognize(patient, args):
    def operation(conn, effects):
        doc_id = args["doc_id"]
        commit = args.get("commit", False)
        if commit and conn.execute(
            """SELECT 1 FROM uploads AS u LEFT JOIN committed_uploads AS c ON c.doc_id=u.id
               WHERE u.id=? AND u.patient=? AND (c.doc_id IS NOT NULL OR EXISTS (
                   SELECT 1 FROM facts WHERE patient=u.patient AND source_ref=u.id))""",
            (doc_id, patient),
        ).fetchone():
            raise ledger.RuleError("invalid_argument", "这份报告已经入账，可用更正功能修改")
        candidates = uploads.recognize(patient, doc_id)
        data = {"doc_id": doc_id, "candidates": candidates, "committed": False}
        if commit:
            when = candidates[0]["observed_at"]
            if when is None:
                raise ledger.RuleError("invalid_argument", "报告没有可核对的采样日期，请核对后再入账")
            entries = {item["point"]: item["value"] for item in candidates}
            result = ledger.store_batch(conn, effects, patient, entries, when, "lab", source_ref=doc_id,
                                        source_text="上传检验报告", request_id=args["request_id"])
            result.pop("facts", None)
            data.update(result)
            if "recorded" in result:
                conn.execute("INSERT INTO committed_uploads(doc_id) VALUES (?)", (doc_id,))
                data["committed"] = True
            return ledger.dated_result(data)
        return {"data": data}

    return ledger.write(patient, args["request_id"], "doc_recognize", operation, arguments=args)


HANDLERS = {"ledger_add": add, "ledger_query": query, "ledger_correct": correct,
            "ledger_timeline": timeline, "doc_recognize": recognize}
