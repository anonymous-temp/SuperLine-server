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


def _condition_record(patient, args):
    def operation(conn, effects):
        previous = profile.get(patient, conn).get("condition") or {}
        spec_id = args["spec_id"]
        name = args.get("condition_name", "").strip()
        same_condition = previous.get("spec_id") == spec_id and (not name or name == previous.get("condition_name"))
        record = dict(previous) if same_condition else {"spec_id": spec_id}
        if regimen := args.get("regimen", "").strip():
            if regimen != record.get("regimen"):
                record.pop("started_on", None)
            record["regimen"] = regimen
        if name:
            record["condition_name"] = name
        if "started_on" in args:
            record["started_on"] = args["started_on"]
        if record != previous:
            try:
                profile.put(patient, "condition", record, "patient_report", conn)
            except profile.ProfileError as exc:
                raise ledger.RuleError("invalid_argument", "请填写实际治疗方案和有效的开始日期，日期不能晚于今天。") from exc
            effects.append(ledger.forecast_event(patient, "condition_recorded"))
        relation = profile.get(patient, conn).get("kept_for")
        if "kept_for" in args:
            # A record that already holds the speaker's own illness is not turned into a family member's.
            own = previous and not relation and (previous.get("spec_id"), previous.get("condition_name")) != (
                record.get("spec_id"), record.get("condition_name"))
            if own:
                raise ledger.RuleError("invalid_argument", "这份健康记录已经记了说话的人自己的病情，不能改成替家人记；家人的情况可以记进记忆。")
            try:
                profile.put(patient, "kept_for", args["kept_for"], "patient_report", conn)
            except profile.ProfileError as exc:
                raise ledger.RuleError("invalid_argument", "kept_for 填家属对病人的称呼，比如“爸爸”，12 个字以内。") from exc
            new_relation = profile.get(patient, conn)["kept_for"]
            if previous and relation and relation != new_relation and args.get("rebind") is not True:
                raise ledger.RuleError("invalid_argument", f"这份健康记录记的是你{relation}的情况，不能改成你{new_relation}的；"
                                       f"{new_relation}的情况可以记进记忆。")
            relation = new_relation
        if relation:
            return {"data": {**record, "kept_for": relation},
                    "say": f"病情已记下。这份健康记录记的是你{relation}的情况，后面的化验、用药和提醒都记在这里。"}
        return {"data": record, "say": "病情已记下。"}

    return ledger.write(patient, args["request_id"], "condition_record", operation, arguments=args)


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
    allowed = wm.care_plan(patient).get("scales", [])
    planned = profile.value(patient, "scales", allowed)
    return [scale for scale in planned if scale in allowed]


def due_scales(patient, *, questions=False):
    result = []
    for scale in planned_scales(patient, clock.real.now()):
        keys = SCALES[scale]
        rows = [row for key in keys if (row := ledger.latest(patient, key))]
        last = max(rows, key=lambda row: (row["observed_at"], row["id"]), default=None)
        days = (clock.real.today() - date.fromisoformat(last["observed_at"][:10])).days if last else None
        if days is None or days >= INTERVALS[scale]:
            scale_info = {"scale": scale, "last_done": ledger.display_observed(last)[:10] if last else None,
                          "days_since": days}
            if questions:
                scale_info["questions"] = [_question(key) for key in keys]
            result.append(scale_info)
    return result


def _checkin(patient, args):
    def operation(conn, effects):
        checkin = wm.care_plan(patient).get("checkin", {})
        entries = {point: args[key] for key, point in checkin.items() if key in args}
        if not entries:
            raise ledger.RuleError("invalid_argument", "请填写当前随访可记录的项目。", allowed=list(checkin))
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
        if scale not in wm.care_plan(patient).get("scales", []):
            raise ledger.RuleError("feature_unavailable", "当前病种不使用这份问卷。")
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
    data = {"state_est": {**estimate, "estimate": True}, "level_est": estimate.get("level"),
            "latest": latest, "next_visit": next((item for item in upcoming if item["service"] == "clinic"), None),
            "beacons": population.patient_beacons(patient)}
    if condition := profile.value(patient, "condition"):
        data["condition"] = condition
    if wm.care_plan(patient).get("next_injection"):
        injection = bookings.next_injection(patient)
        data["next_injection"] = injection["date"] if injection else None
    return {"data": data, **({"say": estimate["message"]} if estimate.get("message") else {})}


def _known_point(key):
    if key not in points.ALL:
        raise ledger.RuleError("invalid_point", "这一项记不了", point=key)


def _baseline(patient, args):
    key = args["point"]
    _known_point(key)
    return {"data": {**wm.baseline({"patient": patient, "point": key}, now=clock.real.now()), "estimate": True}}


def _peers(patient, args):
    result = wm.peers({"patient": patient}, now=clock.real.now())
    result["cohort_size"] = len(result.pop("peers", []))
    key = args.get("point") or (result.get("position") or {}).get("of_point")
    if key:
        _known_point(key)
    return {"data": {**result, "requested_point": key, "estimate": True},
            "say": result.get("message") or "这是与模型参考组的比较。"}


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
    if result.get("reason"):
        return {"data": {**data, "reason": result["reason"]}, "say": result["message"]}
    # Mobile's legacy recovery card is specific to pad counts.
    card = None
    if disease["outcome"]["id"] == "pads":
        from ..wm import specs
        chart = {"weeks": reference["quantiles"]["weeks"], "current": _curves(reference),
                 "goal_line": specs.get(disease["id"]).goal["threshold"], "start": reference["start"], "note": "病程推演"}
        if scenario is not None:
            chart["scenario"] = {"label": result["scenario_label"], **_curves(result)}
        card = store.create_card(patient, "chart.recovery", "病程推演", chart)
    else:
        data["quantiles"] = result["quantiles"]
    if scenario is not None:
        event = ledger.forecast_event(patient, "what_if")
        event["source"] = "app"
        event["data"]["scenario"] = scenario
        bus.publish(event)
    if current is not None:
        data["current_goal"] = current["goal"]
    return {"data": data, **({"card": card} if card else {}), "say": "以下是按你的记录和所选情景做的病程推演。"}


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
    "chest_pain": "胸口疼、发紧或压着疼，还出冷汗，可能是心脏的急症。",
    "stroke_signs": "一侧手脚没劲或发麻、嘴歪、说话不清，可能是中风，越早送医越好。",
    "unconscious_or_seizure": "叫不醒、晕倒或抽搐，要马上急救。",
    "severe_allergy": "嘴唇、舌头或喉咙肿起来，或起疹子还喘不上气，是严重过敏。",
    "sudden_severe_headache": "突然头痛得厉害，像这辈子最疼的一次，要马上急救。",
    "low_blood_sugar": "心慌、出汗、手抖、发迷糊，可能是低血糖：能吞咽就先吃糖或喝含糖饮料，十五分钟不缓解或人不清醒就打 120。",
    "vomiting_blood_or_black_stool": "吐血或拉黑便、血便，要马上去急诊。",
    "self_harm_thoughts": "有伤害自己的念头，请马上告诉身边的人，打 120 或去急诊。",
}
# Signs that need an ambulance rather than a trip to the clinic: the reply starts with calling 120.
EMERGENCY_FLAGS = {"breathing_chest_or_consciousness", "chest_pain", "stroke_signs", "unconscious_or_seizure",
                   "severe_allergy", "sudden_severe_headache", "self_harm_thoughts"}
FEVER_C = 38.5
# Without a warning sign the tool only says how urgent it is, and the reply answers the question itself. It used to
# hand back 「给门诊打个电话」 as the line to say, and a person asking why they cough got that and nothing else
# (owner's phone test, 2026-12-07).
# The line is guidance for the reply, not words to repeat: a reply that opened with 「没有危险信号，还是该找医生看看」
# still made the person wait for the answer (lab check, 2026-12-07).
ANSWER_FIRST = "第一句就回答对方问的：常见的原因、在家怎么缓解；再说出现哪些变化要去看医生。用大白话，不下诊断，不复述这条说明。"
COURSE = {
    "mild_or_resolved": ("self_care", ANSWER_FIRST, "说的情况比较轻，或者已经好了，没有危险信号。"),
    "persistent_or_worse": ("see_doctor", ANSWER_FIRST + "最后一句建议找医生看看。", "一直不好或在加重，没有危险信号，要找医生看看。"),
    "unclear": ("self_care", ANSWER_FIRST, "没说到危险信号。"),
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
    if any(flag in EMERGENCY_FLAGS for flag in flags):
        action, say = "call_emergency", "马上打 120。"
    elif reasons:
        action, say = "go_now", "马上去医院。"
    else:
        action, say, reason = COURSE[args.get("course") or "unclear"]
        reasons = [reason]
    return {"data": {"action": action, "reasons": reasons, "since": args.get("since"),
                     "temperature_c": temperature}, "say": say}


HANDLERS = {
    "condition_record": _condition_record, "checkin": _checkin, "scale_due": _scale_due, "scale_submit": _scale_submit, "status_read": _state,
    "forecast": _forecast, "baseline": _baseline, "peers_compare": _peers, "symptom_triage": _triage,
}
