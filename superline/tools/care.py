"""Check-ins, questionnaires, recovery tools, and symptom triage."""
from datetime import date

from .. import bus, clock, ledger, points, population, profile, wm
from ..appapi import store
from ..hospital import bookings

SCALES = {
    "ICIQ": [f"point_{n}" for n in range(627, 633) if f"point_{n}" in points.ALL],
    "EPIC26": [f"point_{n}" for n in range(640, 651) if f"point_{n}" in points.ALL],
    "SSRS": sorted(key for key, point in points.ALL.items() if point.group == "ssrs"),
    "PFMT": ["point_716", "point_718"],
}
INTERVALS = {"ICIQ": 28, "EPIC26": 84, "SSRS": 180, "PFMT": 7}
CHECKIN = {"pads": "x_pads", "nocturia": "x_nocturia", "pfmt_sets": "x_pfmt_sets", "symptoms": "x_symptom"}


def _question(key):
    point = points.ALL[key]
    data = {"point": key, "text": point.name, "type": point.kind}
    if point.options:
        data["options"] = list(point.options)
    if point.multiple:
        data["multiple"] = True
    if key == "point_631":
        data.update(minimum=0, maximum=10)
    return data


def planned_scales(patient, now):
    planned = profile.value(patient, "scales")
    if planned is not None:
        return planned
    return [scale for scale, keys in SCALES.items()
            if any(ledger.patient_facts(patient, key, now=now, limit=1) for key in keys)]


def due_scales(patient, *, questions=False):
    result = []
    for scale in planned_scales(patient, clock.real.now()):
        keys = SCALES[scale]
        rows = [row for key in keys if (row := ledger.latest(patient, key))]
        last_done = max((row["observed_at"][:10] for row in rows), default=None)
        days = (clock.real.today() - date.fromisoformat(last_done)).days if last_done else None
        if days is None or days >= INTERVALS[scale]:
            scale_info = {"scale": scale, "last_done": last_done, "days_since": days}
            if questions:
                scale_info["questions"] = [_question(key) for key in keys]
            result.append(scale_info)
    return result


def _checkin(patient, args):
    def operation(conn, effects):
        entries = {point: args[key] for key, point in CHECKIN.items() if key in args}
        when = ledger.observation_date(args.get("observed_at"), args.get("source_text"))
        result = ledger.store_batch(conn, effects, patient, entries, when, "checkin",
                                    source_text=args.get("source_text"), request_id=args["request_id"])
        due = [item["scale"] for item in due_scales(patient)]
        result.pop("facts", None)
        result["due_scales"] = due
        reply = ledger.dated_result(result)
        if result.get("status") == "already_recorded":
            existing = ledger.checkin_items(conn, patient, when[:10])
            result["existing_items"] = existing
            items = "、".join(f"{row['name']} {row['value']}{' ' + row['unit'] if row['unit'] else ''}"
                             for row in existing)
            reply["say"] = f"{int(when[5:7])} 月 {int(when[8:10])} 日已经记过：{items}。要改跟我说。"
        if result.get("recorded"):
            labels = {"pads": ("用了", " 片垫"), "nocturia": ("夜里起了", " 次"),
                      "pfmt_sets": ("练了", " 组盆底肌")}
            parts = [f"{prefix} {args[key]}{unit}" for key, (prefix, unit) in labels.items() if key in args]
            # FX6C: Say the symptom that was recorded in his words (DV R1c: a fever was stored silently).
            symptom = str(args.get("symptoms") or "").strip().rstrip("。")
            if parts or symptom:
                day = date.fromisoformat(when[:10])
                said = "、".join(parts) + (("；" if parts else " ") + f"你说的症状：{symptom}" if symptom else "")
                reply["say"] = f"记下了，{day.month} 月 {day.day} 日" + said + "。"
        if due:
            reply["say"] += " 还有份问卷该填了。"
        return reply

    return ledger.write(patient, args["request_id"], "checkin", operation, arguments=args)


def _scale_submit(patient, args):
    def operation(conn, effects):
        scale, answers = args["scale"], args["answers"]
        invalid = next((key for key in answers if key not in SCALES[scale]), None)
        if invalid is not None:
            raise ledger.RuleError("invalid_point", "这一项记不了", point=invalid, allowed=SCALES[scale])
        result = ledger.store_batch(conn, effects, patient, answers, args.get("observed_at"), "scale",
                                    request_id=args["request_id"], scale=scale)
        result.pop("facts", None)
        return ledger.dated_result({**result, "scale": scale, "next_due_in_days": INTERVALS[scale]})

    return ledger.write(patient, args["request_id"], "scale_submit", operation, arguments=args)


def _scale_due(patient, args):
    return {"data": {"scales": due_scales(patient, questions=True)}}


def _state(patient, args):
    now = clock.real.now()
    estimate = wm.state({"patient": patient}, now=now)
    from .overview import reading_points
    latest = {key: ledger.patient_facts(patient, key, now=now, limit=1)[0] for key in reading_points(patient, now)}
    upcoming = bookings.list_bookings(patient, status="booked") if profile.simulated_hospital(patient) else []
    injection = bookings.next_injection(patient)
    return {
        "data": {"state_est": {**estimate, "estimate": True}, "level_est": estimate.get("level"),
                 "latest": latest, "next_injection": injection["date"] if injection else None,
                 "next_visit": next((item for item in upcoming if item["service"] == "clinic"), None),
                 "beacons": population.patient_beacons(patient)},
        "say": "恢复情况是估计的。",
    }


def _known_point(key):
    if key not in points.ALL:
        raise ledger.RuleError("invalid_point", "这一项记不了", point=key)


def _baseline(patient, args):
    key = args["point"]
    _known_point(key)
    return {"data": {**wm.baseline({"patient": patient, "point": key}, now=clock.real.now()), "estimate": True},
            "say": "这是按已有记录算出的估计。"}


def _peers(patient, args):
    result = wm.peers({"patient": patient}, now=clock.real.now())
    result["cohort_size"] = len(result.pop("peers", []))
    key = args.get("point") or (result.get("position") or {}).get("of_point")
    if key:
        _known_point(key)
    return {"data": {**result, "requested_point": key, "estimate": True}, "say": "这是与模拟人群的汇总比较。"}


def _curves(result):
    quantiles = result["quantiles"]
    return {key: quantiles[key] for key in ("p50", "p10", "p25", "p75", "p90") if key in quantiles}


def _forecast(patient, args):
    req = {"patient": patient, "n": 1000, "stream": False}
    if "weeks" in args:
        req["weeks"] = args["weeks"]
    sets = args.get("pfmt_sets_per_day")
    scenario = args.get("scenario") or ({"pfmt_sets_per_day": sets} if sets is not None else None)
    compare = scenario is not None and args.get("compare_current", True)
    now = clock.real.now()
    current = wm.predict({**req, "scenario": None}, now=now) if compare else None
    result = wm.predict({**req, "scenario": scenario}, now=now)
    reference = current if current is not None else result
    disease = result.get("disease")
    data = {key: result[key] for key in ("scenario", "weeks", "n", "start", "goal", "disease", "model")}
    data["estimate"] = True
    if not disease or result["start"].get("value") is None:
        return {"data": data, "say": "目前资料不足，无法生成个人病程推演。"}
    # Mobile's legacy recovery card is specific to pad counts.
    card = None
    if disease["outcome"]["id"] == "pads":
        from ..wm import specs
        chart = {"weeks": reference["quantiles"]["weeks"], "current": _curves(reference),
                 "goal_line": specs.get(disease["id"]).goal["threshold"], "start": reference["start"], "note": "估计"}
        if scenario is not None:
            chart["scenario"] = {"label": result["scenario_label"], **_curves(result)}
        card = store.create_card(patient, "chart.recovery", "往后会怎样（估计）", chart)
    else:
        data["quantiles"] = result["quantiles"]
    if scenario is not None:
        event = ledger.forecast_event(patient, "what_if")
        event["source"] = "app"
        event["data"]["scenario"] = scenario
        bus.publish(event)
    if current is not None:
        data["current_goal"] = current["goal"]
    return {"data": data, **({"card": card} if card else {}), "say": "这是模拟模型按现有记录生成的估计。"}


# Warning signs the model identified in what the patient said (tool field `red_flags`); each maps to the action and
# the plain reason below. Reading the description (negation, "no fever", how bad) is the model's job; this table
# only decides what to do about a named sign. Fever counts from 38.5 ℃ (`temperature_c`, a number).
RED_FLAGS = {
    "blood_in_urine": "尿里看得见血，要尽快去医院看。",
    "cannot_urinate": "一点尿都排不出来，要尽快去医院。",
    "severe_abdominal_pain": "肚子突然很疼或疼得厉害，要去医院看。",
    "injection_site_pus": "打针的地方流脓，或者越来越红肿，要尽快去看。",
    "breathing_chest_or_consciousness": "喘不上气、胸口疼或人发迷糊，要马上去急诊。",
    "heavy_bleeding": "出血止不住，要马上去急诊。",
}
FEVER_C = 38.5
COURSE = {
    "mild_or_resolved": ("self_care", "可以先看看。要是一直不好、又犯了或更重了，就给门诊打电话。",
                         "你说的情况比较轻，或者已经好了，留意着就行。"),
    "persistent_or_worse": ("call_clinic", "给门诊打个电话，让医生护士看看。", "一直不好或更重了，找医生护士看看病情和用药。"),
    "unclear": ("call_clinic", "给门诊打个电话，让医生护士看看。", "光听这些判断不了，门诊可以细问。"),
}


def _triage(patient, args):
    symptom = args["symptom"].strip()
    if not symptom:
        raise ledger.RuleError("invalid_argument", "请描述现在的症状")
    if not isinstance(args.get("red_flags"), list) or args.get("course") not in COURSE:
        raise ledger.RuleError("invalid_argument", "请先核对危险信号和症状经过，再进行分诊。")
    flags = args["red_flags"]
    unknown = [flag for flag in flags if flag not in RED_FLAGS]
    if unknown:
        raise ledger.RuleError("invalid_argument", "red_flags 的取值有误", allowed=sorted(RED_FLAGS))
    temperature = args.get("temperature_c")
    if temperature is not None and (isinstance(temperature, bool) or not isinstance(temperature, (int, float))
                                    or not 30 <= temperature <= 45):
        raise ledger.RuleError("invalid_argument", "体温应在 30 到 45 ℃ 之间")
    reasons = [RED_FLAGS[flag] for flag in dict.fromkeys(flags)]
    if temperature is not None and temperature >= FEVER_C:
        reasons.insert(0, f"体温到了 {temperature:g} ℃，要尽快看医生。")
    if reasons:
        action, say = "go_now", "马上去医院。"
    else:
        action, say, reason = COURSE[args.get("course") or "unclear"]
        reasons = [reason]
    return {"data": {"action": action, "reasons": reasons, "since": args.get("since"),
                     "temperature_c": temperature}, "say": say}


HANDLERS = {
    "checkin": _checkin, "scale_due": _scale_due, "scale_submit": _scale_submit, "status_read": _state,
    "forecast": _forecast, "baseline": _baseline, "peers_compare": _peers, "symptom_triage": _triage,
}
