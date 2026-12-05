"""Patient facts, read queries, and atomic ledger mutations."""
import hashlib
import json
import logging
import math
from threading import Lock
from datetime import date, datetime

from .. import bus, clock, db, ids, lab_flags, points, population
from ..config import HOSPITAL_DIRECTORY

SOURCES = {"seed", "sim", "checkin", "scale", "lab", "doc", "booking", "medication", "correction", "patient_report", "sim_hospital"}
GROUPS = {
    "continence": {"continence", "pad", "iciq", "epic", "pfmt"},
    "labs": {"lab", "labs"},
    "vitals": {"vitals"},
    "drugs": {"drug", "drugs"},
    "scales": {"iciq", "epic", "ssrs", "pfmt", "pad"},
    "visits": {"visit", "visits"},
}
FORECAST_GROUPS = {"continence", "pad", "iciq", "epic", "pfmt", "ssrs"}
LEVEL_POINTS = {"x_pads", "x_leak_g", "point_637", "point_639"}
CHECKIN_POINTS = {"x_pads", "x_nocturia", "x_pfmt_sets", "x_symptom"}
LAB_GROUPS = {"lab", "labs"}
LAB_POINTS = {"x_leak_g", "point_409", "point_637", "point_638"} | {
    key for key, point in points.ALL.items() if point.group in LAB_GROUPS
}
VITAL_POINTS = {key for key, meta in points.CLINICAL_LABELS["measurements"].items() if meta["kind"] == "vital"}
SOURCE_LABELS = {"patient_report": "你说的", "lab": "化验单", "sim_hospital": HOSPITAL_DIRECTORY["name"]}
log = logging.getLogger(__name__)
_delivery_lock = Lock()


class RuleError(Exception):
    def __init__(self, code, message, retry=False, **details):
        super().__init__(message)
        self.code, self.message, self.retry = code, message, retry
        self.error = {"code": code, "message": message, "retry": retry, **details}


def observed(value=None, *, allow_future=False, allow_month=False):
    if value is None:
        return clock.real.today().isoformat()
    try:
        if allow_month and len(value) == 7:
            value += "-01"
        if len(value) == 10:
            parsed_day = date.fromisoformat(value)
            normalized = parsed_day.isoformat()
            future = parsed_day > clock.real.today()
        else:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                raise ValueError
            normalized = parsed.astimezone(clock.TZ).isoformat()
            future = parsed > clock.real.now()
    except (TypeError, ValueError) as exc:
        raise RuleError("invalid_argument", "日期或时间格式有误") from exc
    if not allow_future and future:
        raise RuleError("future_observation", "只能记录已经发生的事")
    return normalized


def observation_date(value, source_text=None):
    """The model fills `observed_at` from what the patient said (the date table is in its context); an absent date
    is today. The patient's words are never parsed for a day here."""
    return observed(value)


def display_observed(fact):
    when = fact["observed_at"]
    return when[:7] if fact.get("observed_precision") == "month" else when


def display_fact(fact):
    return {**fact, "observed_at": display_observed(fact)} if fact.get("observed_precision") == "month" else fact


def dated_result(data):
    fact = data.get("fact") or data.get("existing") or {}
    when = data["observed_at"]
    if fact.get("observed_precision") == "month":
        day = f"{int(when[5:7])} 月"
        data = {**data, "observed_at": when[:7], "observed_precision": "month"}
        for key in ("fact", "existing"):
            if key in data:
                data[key] = display_fact(data[key])
        if "facts" in data:
            data["facts"] = [display_fact(row) for row in data["facts"]]
    else:
        observed_day = date.fromisoformat(when[:10])
        day = f"{observed_day.month} 月 {observed_day.day} 日"
    say = f"{day} 已经记过了，要改跟我说。" if data.get("status") == "already_recorded" else f"记下了，算 {day} 的。"
    if fact.get("source_kind") == "patient_report":
        say = f"{day} 你说过的已经记了，要改跟我说。" if data.get("status") == "already_recorded" else f"记下了，算 {day}，是你自己说的。"
    return {"data": data, "say": say}


def validate(point, value):
    info = points.ALL.get(point) if isinstance(point, str) else None
    if info is None:
        raise RuleError("invalid_point", "这一项记不了", point=point)
    lo, hi = (0, 10) if point == "point_631" else (info.lo, info.hi)
    bad = info.check(value)
    if info.kind == "number" and not bad:
        bad = (abs(value) >= 1e150 or (isinstance(value, float) and not math.isfinite(value))
               or (lo is not None and value < lo) or (hi is not None and value > hi))
    if info.kind == "choice" and isinstance(value, list) and not bad:
        bad = len(value) != len(set(value))
    if point == "x_symptom" and isinstance(value, str) and len(value) > 80:
        bad = True
    if bad:
        details = {"point": point}
        if info.options:
            details["allowed"] = list(info.options)
        if lo is not None:
            details["minimum"] = lo
        if hi is not None:
            details["maximum"] = hi
        raise RuleError("invalid_value", f"{info.name}的取值有误", **details)


def fact_from_row(row):
    fact = dict(row)
    fact["value"] = json.loads(fact.pop("value_json"))
    if metadata := fact.pop("lab_json", None):
        lab = json.loads(metadata)
        fact.update(lab, **lab_flags.flag(fact["value"], lab.get("reference_range"),
                                          qualifier=lab.get("qualifier"), report_flag=lab.get("report_flag")))
    point = points.ALL.get(fact["point"])
    fact["name"] = point.name if point else {"x_age": "年龄"}.get(fact["point"], fact["point"])
    if label := SOURCE_LABELS.get(fact["source_kind"]):
        fact["source_label"] = label
    return fact


def _date_filters(clauses, values, since, until, column="observed_at"):
    if since is not None:
        start = observed(since, allow_future=True)
        clauses.append(f"{column} >= ?")
        values.append(start)
    if until is not None:
        end = observed(until, allow_future=True)
        if len(end) == 10:
            clauses.append(f"substr({column}, 1, 10) <= ?")
        else:
            clauses.append(f"{column} <= ?")
        values.append(end)


def facts(patient, point=None, since=None, until=None, status="active", *, group=None, limit=None, as_of=None):
    clauses, values = ["patient=?"], [patient]
    if point is not None:
        clauses.append("point=?")
        values.append(point)
    if status is not None:
        clauses.append("status=?")
        values.append(status)
    if group and group != "all":
        if group not in GROUPS:
            raise RuleError("invalid_argument", "这一项记不了分组")
        if group == "labs":
            keys = sorted(LAB_POINTS)
        elif group == "vitals":
            keys = sorted(VITAL_POINTS)
        else:
            keys = [key for key, info in points.ALL.items() if info.group in GROUPS[group]]
        clauses.append(f"point IN ({','.join('?' for _ in keys)})")
        values.extend(keys)
    _date_filters(clauses, values, since, until)
    _date_filters(clauses, values, None, as_of)
    sql = "SELECT * FROM facts WHERE " + " AND ".join(clauses) + " ORDER BY observed_at DESC, id DESC"
    if limit is not None:
        sql += " LIMIT ?"
        values.append(limit)
    return [fact_from_row(row) for row in db.connect().execute(sql, values)]


def patient_facts(patient, *args, now=None, **kwargs):
    return facts(patient, *args, as_of=(now or clock.real.now()).isoformat(), **kwargs)


def latest(patient, point):
    return next(iter(facts(patient, point, limit=1)), None)


def timeline(patient, since=None, until=None, *, limit=None, as_of=None):
    result = [{"kind": "fact", "at": f["observed_at"], "data": f}
              for f in facts(patient, since=since, until=until, limit=limit, as_of=as_of)]
    for kind, table, column, extra in (
        ("booking", "bookings", "date", []),
        ("message", "inbox", "created_at", ["created_at IS NOT NULL"]),
    ):
        clauses = ["patient=?", *extra]
        params = [patient]
        _date_filters(clauses, params, since, until, column)
        if kind == "message":
            _date_filters(clauses, params, None, as_of, column)
        fields = ("id, patient, service, dept, date, time, status, proposal_id" if kind == "booking"
                  else "id, kind, speak, prompt_hint, card, priority, created_at")
        sql = f"SELECT {fields} FROM {table} WHERE " + " AND ".join(clauses)
        sql += f" ORDER BY {column} DESC," + (" time DESC," if kind == "booking" else "") + " id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        for row in db.connect().execute(sql, params):
            at = f"{row['date']}T{row['time']}:00+08:00" if kind == "booking" else row["created_at"]
            result.append({"kind": kind, "at": at, "data": dict(row)})
    result.sort(key=lambda item: item["at"], reverse=True)
    return result[:limit]


def request_hash(arguments):
    try:
        payload = json.dumps({k: v for k, v in arguments.items() if k != "request_id"},
                             sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    except ValueError as exc:
        raise RuleError("invalid_argument", "参数包含无效数值") from exc
    return hashlib.sha256(payload.encode()).hexdigest()


def replay(conn, patient, request_id, tool, args_hash):
    if request_id is None:
        return None
    if not isinstance(request_id, str) or not ids.REQUEST_RE.fullmatch(request_id):
        raise RuleError("invalid_argument", "请求编号格式有误")
    row = conn.execute("SELECT tool,args_hash,result_json FROM write_results WHERE patient=? AND request_id=?",
                       (patient, request_id)).fetchone()
    if row is None:
        return None
    if row["tool"] != tool or row["args_hash"] != args_hash:
        raise RuleError("invalid_argument", "请求编号已用于另一项操作")
    result = json.loads(row["result_json"])
    if tool in {"ledger_add", "ledger_correct"}:
        data = result["data"]
        fact = data.get("fact") or data.get("existing") or {}
        source = conn.execute("SELECT source_kind FROM facts WHERE patient=? AND id=?",
                              (patient, fact.get("id"))).fetchone()
        if source and source[0] in SOURCE_LABELS and fact.get("source_kind") != source[0]:
            fact.update(source_kind=source[0], source_label=SOURCE_LABELS[source[0]])
            result.update(dated_result(data))
    return {**result, "duplicate": True}


def remember(conn, patient, request_id, tool, args_hash, result):
    if request_id is not None:
        stamp = clock.real.iso()
        if tool != "add_fact":
            result.setdefault("as_of", stamp)
        conn.execute(
            "INSERT INTO write_results(patient,request_id,tool,result_json,created_at,args_hash) VALUES (?,?,?,?,?,?)",
            (patient, request_id, tool, json.dumps(result, ensure_ascii=False, allow_nan=False), stamp, args_hash),
        )


def write(patient, request_id, tool, operation, *, arguments):
    """Tie the result to its write and publish only committed effects."""
    effects = []
    args_hash = request_hash(arguments) if request_id is not None else None
    with db.tx() as conn:
        result = replay(conn, patient, request_id, tool, args_hash)
        if result is not None:
            return result
        result = operation(conn, effects)
        remember(conn, patient, request_id, tool, args_hash, result)
        reserve_events(conn, effects)
    publish_pending()
    return result


def reserve_events(conn, effects):
    if effects:
        for event in effects:
            event["id"] = bus.reserve_id()
            event.setdefault("sim_time", clock.iso())
            actor = event["actor"] if event["actor"]["type"] == "patient" else event.get("target") or {}
            conn.execute("INSERT INTO ledger_events VALUES(?,?,?)",
                         (event["id"], actor.get("id"), json.dumps(event, ensure_ascii=False)))


def publish_pending():
    """Drain committed effects in ID order. A failed projection is retried by the scheduler."""
    conn = db.connect()
    with _delivery_lock:
        for row in conn.execute("SELECT id,payload FROM ledger_events ORDER BY id").fetchall():
            event = json.loads(row["payload"])
            try:
                projected = event["kind"].startswith("patient.") and population.apply_external(event)
            except Exception:
                log.exception("population projection deferred for event %s", event["id"])
                break
            if not projected:
                bus.publish(event)
            conn.execute("DELETE FROM ledger_events WHERE id=?", (row["id"],))


def patient_event(patient, kind, data, text, **extra):
    return {"kind": f"patient.{kind}", "source": "app", "actor": {"type": "patient", "id": patient},
            "data": data, "text": text, "counts": [], **extra}


def forecast_event(patient, reason):
    return {"kind": "system.forecast", "source": "system", "actor": {"type": "system", "id": "forecast"},
            "target": {"type": "patient", "id": patient}, "data": {"reason": reason}, "text": "病程推演的数据已更新。"}


def _natural(conn, patient, point, day, source_kind, exclude=None, *, report_sources=False, precision=None):
    if precision == "month":
        return conn.execute(
            """SELECT * FROM facts WHERE patient=? AND point=? AND observed_at=? AND observed_precision='month'
               AND status='active' AND id IS NOT ? ORDER BY id DESC LIMIT 1""",
            (patient, point, day, exclude),
        ).fetchone()
    sources = (source_kind,)
    if report_sources:
        sources = ("lab", "doc", "sim_hospital")
    elif point in CHECKIN_POINTS and source_kind in {"checkin", "seed"}:
        sources = ("checkin", "seed")
    elif point in LAB_POINTS and source_kind in {"lab", "doc"}:
        sources = ("lab", "doc")
    elif source_kind not in {"checkin", "scale", "lab", "patient_report"}:
        return None
    return conn.execute(
        f"""WITH RECURSIVE related(id, parent, source, root) AS (
             SELECT id, supersedes, source_kind, id FROM facts
              WHERE patient=? AND point=? AND substr(observed_at,1,10)=?
                AND observed_precision IS NULL AND status='active'
             UNION ALL
             SELECT f.id, f.supersedes, f.source_kind, r.root FROM facts f JOIN related r ON f.id=r.parent
           ) SELECT facts.* FROM related JOIN facts ON facts.id=related.root
              WHERE related.source IN ({','.join('?' for _ in sources)}) AND related.root IS NOT ?
                AND (facts.source_kind='correction' OR related.id=related.root)
              ORDER BY facts.observed_at DESC, facts.id DESC LIMIT 1""",
        (patient, point, day, *sources, exclude),
    ).fetchone()


def checkin_items(conn, patient, day):
    items = []
    for point in sorted(CHECKIN_POINTS):
        if row := _natural(conn, patient, point, day, "checkin"):
            fact = fact_from_row(row)
            items.append({key: fact[key] for key in ("id", "point", "name", "value")} |
                         {"unit": points.ALL[point].unit or None})
    return items


def _original_source(conn, old):
    while old["source_kind"] == "correction" and old["supersedes"] is not None:
        old = conn.execute("SELECT * FROM facts WHERE id=?", (old["supersedes"],)).fetchone()
    return old["source_kind"]


def _latest_value(conn, patient, point):
    row = conn.execute(
        "SELECT value_json FROM facts WHERE patient=? AND point=? AND status='active' ORDER BY observed_at DESC, id DESC LIMIT 1",
        (patient, point),
    ).fetchone()
    return json.loads(row[0]) if row else None


def _latest_indicator(conn, patient, primary, mapped):
    row = conn.execute(
        """SELECT value_json FROM facts WHERE patient=? AND point IN (?,?) AND status='active'
           ORDER BY observed_at DESC,id DESC LIMIT 1""",
        (patient, primary, mapped),
    ).fetchone()
    return json.loads(row[0]) if row else None


def _level(conn, patient):
    return points.continence_level(_latest_indicator(conn, patient, "x_pads", "point_639"),
                                   _latest_indicator(conn, patient, "x_leak_g", "point_637"))


def _delta(conn, patient, point, value):
    info = points.ALL[point]
    if not point.startswith("point_"):
        return lambda: []
    if info.kind == "number":
        before = _latest_value(conn, patient, point)

        def numeric():
            after = _latest_value(conn, patient, point)
            if before == after:
                return []
            return [{"point": point, "sum": (after or 0) - (before or 0),
                     "sumsq": (after or 0) ** 2 - (before or 0) ** 2,
                     "n": int(after is not None) - int(before is not None)}]

        return numeric
    options = set(value if isinstance(value, list) else [value])
    for row in conn.execute("SELECT value_json FROM facts WHERE patient=? AND point=?", (patient, point)):
        prior = json.loads(row[0])
        options.difference_update(prior if isinstance(prior, list) else [prior])
    return lambda: [{"point": point, "option": option, "delta": 1} for option in sorted(options)]


LAB_MIRRORS = {"point_409": "x_glucose", "point_637": "x_leak_g"}


def _lab_points(entries):
    extended = dict(entries)
    for mirror, original in LAB_MIRRORS.items():
        if original in entries:
            extended[mirror] = entries[original]
    if "x_leak_g" in entries:
        leak = entries["x_leak_g"]
        options = points.ALL["point_638"].options
        severity = 0 if leak < 2 else 1 if leak <= 10 else 2 if leak <= 50 else 3
        extended["point_638"] = options[severity]
    return extended


def store_batch(conn, effects, patient, entries, when, source_kind, *, source_ref=None,
                source_text=None, request_id=None, old=None, scale=None, panel="随访检验",
                event_data=None, event_extra=None, lab_metadata=None, skip_existing=False):
    """Store a dated batch, optionally omitting observations already on the ledger."""
    if not isinstance(patient, str) or not ids.PATIENT_RE.fullmatch(patient):
        raise RuleError("invalid_argument", "就诊人编号有误")
    precision = "month" if isinstance(when, str) and len(when) == 7 else None
    when = observed(when, allow_month=True)
    if (source_kind not in SOURCES or (source_kind == "correction" and old is None)
            or (old is not None and source_kind not in {"correction", "patient_report"})):
        raise RuleError("invalid_argument", "事实来源或更正对象有误")
    if not entries:
        raise RuleError("invalid_argument", "请至少填写一项")
    if source_text is not None and (not isinstance(source_text, str) or len(source_text) > 200):
        raise RuleError("invalid_argument", "来源原话最多 200 字")
    original = _original_source(conn, old) if source_kind == "correction" else source_kind
    for point, value in entries.items():
        validate(point, value)
    add_lab_points = old is None and source_kind in SOURCE_LABELS
    if add_lab_points and not skip_existing:
        entries = _lab_points(entries)
    skipped = {}

    def existing_fact(point):
        return _natural(conn, patient, point, when[:10], original, old["id"] if old else None,
                        report_sources=skip_existing and original in {"lab", "sim_hospital"}, precision=precision)

    for point in entries:
        if existing := existing_fact(point):
            if not skip_existing:
                return {"status": "already_recorded", "existing": fact_from_row(existing), "observed_at": when}
            skipped[point] = existing
    if skip_existing:
        entries = {point: value for point, value in entries.items() if point not in skipped}
        if not entries:
            return {"status": "already_recorded", "existing": fact_from_row(next(iter(skipped.values()))),
                    "observed_at": when, "skipped": list(skipped)}
        if add_lab_points:
            expanded = _lab_points(entries)
            for point in expanded.keys() - entries.keys():
                if existing := existing_fact(point):
                    skipped[point] = existing
            entries = {point: value for point, value in expanded.items() if point not in skipped}
    level_before = _level(conn, patient) if entries.keys() & LEVEL_POINTS else None
    records, deltas = [], []
    lab_metadata = lab_metadata or {}
    for point, value in entries.items():
        metadata = lab_metadata.get(point) or lab_metadata.get(LAB_MIRRORS.get(point))
        encoded_lab = json.dumps(metadata, ensure_ascii=False) if metadata else None
        get_delta = _delta(conn, patient, point, value)
        if old is not None:
            conn.execute("UPDATE facts SET status='superseded' WHERE id=?", (old["id"],))
        row_id = conn.execute(
            """INSERT INTO facts(patient,point,value_json,observed_at,recorded_at,source_kind,source_ref,source_text,
                                 request_id,supersedes,lab_json,observed_precision) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (patient, point, json.dumps(value, ensure_ascii=False, allow_nan=False), when, clock.real.iso(),
             source_kind, source_ref, source_text, request_id if not records else None, old["id"] if old else None,
             encoded_lab, precision),
        ).lastrowid
        records.append(fact_from_row(conn.execute("SELECT * FROM facts WHERE id=?", (row_id,)).fetchone()))
        deltas.append(get_delta())
    # The care-team ledger record is private scheduling data.
    if source_kind not in {"seed", "sim"} and entries.keys() != {"x_care_team"}:
        if event_data is None and original in SOURCE_LABELS:
            event_data = [{"point": fact["point"], "value": fact["value"],
                           "unit": fact.get("unit", points.ALL[fact["point"]].unit), "flag": fact.get("flag", ""),
                           **{key: fact[key] for key in ("flag_source", "flag_label") if key in fact}}
                          for fact in records]
        _queue_events(conn, effects, patient, entries, original, deltas, scale, panel, level_before, when,
                      event_data, event_extra, precision)
    return {"recorded": [fact["id"] for fact in records], "facts": records, "observed_at": when,
            **({"skipped": list(skipped)} if skip_existing else {})}


def _queue_events(conn, effects, patient, entries, source, deltas, scale, panel, level_before, when, event_data,
                  event_extra, precision):
    first = len(effects)
    if source in SOURCE_LABELS:
        items = event_data
        date_label = when[:7] if precision == "month" else when[:10]
        deltas_flat = [delta for group in deltas for delta in group]
        for start in range(0, len(items), 6):
            group = items[start:start + 6]
            keys = {item["point"] for item in group}
            label = SOURCE_LABELS[source]
            effects.append(patient_event(patient, "lab", {"panel": panel, "items": group,
                                                          "source_kind": source, "source_label": label},
                                         f"{date_label} {label}的检验结果已入账。",
                                         counts=[delta for delta in deltas_flat if delta["point"] in keys]))
    elif source == "scale":
        if scale is None:
            from ..tools.care import SCALES
            scale = next((name for name, keys in SCALES.items() if entries.keys() & set(keys)), None)
        deltas_flat = [delta for group in deltas for delta in group]
        answers = {}
        for key, value in entries.items():
            item = {key: value}
            if answers and len(json.dumps({**answers, **item}, ensure_ascii=False).encode()) > 880:
                _scale_event(effects, patient, scale, answers, deltas_flat)
                answers = {}
            answers.update(item)
        _scale_event(effects, patient, scale, answers, deltas_flat)
    elif source == "booking":
        visit = event_data or {"type": "booked", "date": when}
        effects.append(patient_event(patient, "visit", {**visit, "points": entries}, "院内预约已提交。", **(event_extra or {})))
    elif source == "medication" or "x_injection" in entries:
        drug = entries.get("x_injection", next(iter(entries.values())))
        effects.append(patient_event(patient, "medication", {"drug": drug, "route": "injection", "dose": None, "points": entries},
                                     "用药记录已入账。"))
    else:
        for (point, value), counts in zip(entries.items(), deltas):
            effects.append(patient_event(patient, "checkin", {"point": point, "value": value},
                                         f"{points.ALL[point].name}已入账。", counts=counts))
    for event in effects[first:]:
        event["data"]["observed_at"] = when
        if precision:
            event["data"]["observed_precision"] = precision
    if entries.keys() & LEVEL_POINTS:
        level_after = _level(conn, patient)
        if level_after != level_before:
            affected = next((event for event in effects[first:] if event["data"].get("point") in LEVEL_POINTS), effects[first])
            affected["level"] = {"from": level_before, "to": level_after}
    if any(points.ALL[key].group in FORECAST_GROUPS for key in entries):
        effects.append(forecast_event(patient, "ledger"))


def _scale_event(effects, patient, scale, answers, deltas):
    effects.append(patient_event(patient, "scale", {"scale": scale, "points": answers},
                                 "一份问卷已入账。", counts=[delta for delta in deltas if delta["point"] in answers]))


def add_fact(patient, point, value, observed_at, source_kind, source_ref=None,
             request_id=None, source_text=None, *, supersedes=None):
    def operation(conn, effects):
        old = _correction_target(conn, patient, supersedes) if supersedes is not None else None
        if old is not None and point != old["point"]:
            raise RuleError("invalid_point", "要改哪一项，跟我说一声")
        if not isinstance(point, str):
            raise RuleError("invalid_point", "这一项记不了")
        result = store_batch(conn, effects, patient, {point: value}, observed_at, source_kind,
                             source_ref=source_ref, source_text=source_text, request_id=request_id, old=old)
        return result["facts"][0] if "facts" in result else result

    arguments = {"point": point, "value": value, "observed_at": observed_at, "source_kind": source_kind,
                 "source_ref": source_ref, "source_text": source_text, "supersedes": supersedes}
    return write(patient, request_id, "add_fact", operation, arguments=arguments)


def _correction_target(conn, patient, fact_id):
    row = conn.execute("SELECT * FROM facts WHERE patient=? AND id=?", (patient, fact_id)).fetchone()
    if row is None:
        raise RuleError("not_found", "找不到这条记录")
    if row["status"] == "withdrawn":
        raise RuleError("not_found", "这条备注已经撤掉了")
    if row["status"] != "active":
        raise RuleError("invalid_argument", "这条记录已更正，请选择当前记录")
    return row


def correct(conn, effects, patient, args):
    old = _correction_target(conn, patient, args["fact_id"])
    if args.get("withdraw") is True:
        # A note the person gave in their own words is theirs to take back: it leaves the record and every answer
        # (seen 2026-12-04: asked to delete an allergy note, the assistant could only mark it void and said so).
        # Measurements and lab values are corrected, not withdrawn: other records are computed from them.
        if old["point"] != "x_note":
            raise RuleError("invalid_argument", "只有本人说的备注可以撤掉；化验和测量记错了请改成正确的值。")
        conn.execute("UPDATE facts SET status='withdrawn' WHERE id=? AND patient=?", (old["id"], patient))
        return {"status": "withdrawn", "observed_at": display_observed(dict(old)),
                "withdrawn": {"id": old["id"], "point": old["point"], "value": json.loads(old["value_json"])}}
    if "value" not in args and "observed_at" not in args:
        raise RuleError("invalid_argument", "请提供更正后的取值或日期")
    value = args.get("value", json.loads(old["value_json"]))
    when = args.get("observed_at", display_observed(dict(old)))
    why = args.get("reason", old["source_text"])
    original = _original_source(conn, old)
    lab = old["point"] in LAB_POINTS or original in SOURCE_LABELS
    source = "patient_report" if lab else "correction"
    # Only linked facts share this reference. Give direct writes their own correction chain.
    ref = old["source_ref"] or (f"fact:{old['id']}" if lab else None)
    def metadata(row):
        fields = json.loads(row["lab_json"]) if row["lab_json"] else {}
        if "value" in args:
            fields.pop("report_flag", None)
            fields.pop("qualifier", None)
        return {row["point"]: fields}

    result = store_batch(conn, effects, patient, {old["point"]: value}, when, source, source_ref=ref,
                         source_text=why, request_id=args["request_id"], old=old, lab_metadata=metadata(old))
    if "facts" not in result:
        return result
    if lab and old["source_ref"]:
        mirrors = _lab_points({old["point"]: value})
        mirrors.pop(old["point"])
        for point, adjusted in mirrors.items():
            previous = conn.execute(
                """SELECT * FROM facts WHERE patient=? AND point=? AND source_ref=? AND status='active'
                   AND observed_at=? AND observed_precision IS ? ORDER BY id DESC LIMIT 1""",
                (patient, point, old["source_ref"], old["observed_at"], old["observed_precision"]),
            ).fetchone()
            if previous is not None:
                mirrored = store_batch(conn, effects, patient, {point: adjusted}, when, source,
                                       source_ref=ref, source_text=why, old=previous, lab_metadata=metadata(previous))
                if mirrored.get("status") == "already_recorded":
                    raise RuleError("invalid_argument", "所选日期已有对应的检验记录")
    return {"fact": result["facts"][0], "observed_at": result["observed_at"]}


def init():
    from .seed import seed
    conn = db.connect()
    if "args_hash" not in {row["name"] for row in conn.execute("PRAGMA table_info(write_results)")}:
        conn.execute("ALTER TABLE write_results ADD COLUMN args_hash TEXT")
    def legacy_sources(c):
        c.execute("""UPDATE facts SET source_kind='patient_report'
                        WHERE source_kind IN ('lab','correction') AND source_ref GLOB 'tool:*'""")
        c.execute(f"""UPDATE facts SET source_kind='patient_report'
                         WHERE source_kind='correction' AND point IN ({','.join('?' for _ in LAB_POINTS)})
                         AND EXISTS (SELECT 1 FROM write_results WHERE patient=facts.patient
                                     AND request_id=facts.request_id AND tool='ledger_correct')""",
                     tuple(LAB_POINTS))
        # Older mapped corrections had no request ID. Match them to the explicitly identified tool correction.
        c.execute("""UPDATE facts AS mirror SET source_kind='patient_report'
                        WHERE mirror.source_kind='correction' AND mirror.request_id IS NULL
                        AND mirror.point IN ('point_409','point_637','point_638') AND EXISTS (
                            SELECT 1 FROM facts AS main
                            JOIN facts AS previous ON previous.id=main.supersedes
                            JOIN facts AS previous_mirror ON previous_mirror.id=mirror.supersedes
                            WHERE main.patient=mirror.patient AND main.source_kind='patient_report'
                            AND main.point=CASE mirror.point WHEN 'point_409' THEN 'x_glucose' ELSE 'x_leak_g' END
                            AND main.source_ref=mirror.source_ref AND main.observed_at=mirror.observed_at
                            AND main.source_text IS mirror.source_text AND previous.observed_at=previous_mirror.observed_at
                        )""")

    # Rows written by tools before 2026-11 carried lab/correction sources; every database has been through this once.
    db.once(conn, "ledger-legacy-sources-2026-11", legacy_sources)
    seed()


async def operator_ledger(request):
    from ..appapi.auth import operator, respond, with_operator_cookie

    token, fresh = operator(request)
    if not token:
        return respond({"error": "请先登录运维台"}, 401)
    patient = request.path_params["id"]
    q = request.query_params
    try:
        result = respond({"facts": facts(patient, q.get("point"), q.get("since"), q.get("until"), q.get("status", "active"))})
    except RuleError as exc:
        result = respond({"error": exc.error}, 400)
    return with_operator_cookie(request, result, fresh)


def routes():
    from ..appapi.audit import AuditRoute as Route

    return [Route("/api/v1/patients/{id}/ledger", operator_ledger)]
