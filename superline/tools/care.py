"""Check-ins, questionnaires, recovery tools, and symptom triage."""
import re
from datetime import date

from .. import bus, clock, ledger, points, population, wm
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


def due_scales(patient, *, questions=False):
    result = []
    for scale, keys in SCALES.items():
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
            reply["say"] = f"{when[5:10]} 已记过：{items}。可用更正功能修改。"
        if due:
            reply["say"] += " 可以问一下到期的问卷。"
        return reply

    return ledger.write(patient, args["request_id"], "checkin", operation, arguments=args)


def _scale_submit(patient, args):
    def operation(conn, effects):
        scale, answers = args["scale"], args["answers"]
        invalid = next((key for key in answers if key not in SCALES[scale]), None)
        if invalid is not None:
            raise ledger.RuleError("invalid_point", "这个点位不属于所选问卷", point=invalid, allowed=SCALES[scale])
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
    latest = {key: next(iter(ledger.patient_facts(patient, key, now=now, limit=1)), None) for key in ("x_pads", "x_nocturia", "x_pfmt_sets", "x_leak_g",
                                                          "x_tpsa", "x_testosterone", "x_glucose", "point_409")}
    upcoming = bookings.list_bookings(patient, status="booked")
    injection = bookings.next_injection(patient)
    return {
        "data": {"state_est": {**estimate, "estimate": True}, "level_est": estimate.get("level"),
                 "latest": latest, "next_injection": injection["date"] if injection else None,
                 "next_visit": next((item for item in upcoming if item["service"] == "clinic"), None),
                 "beacons": population.patient_beacons(patient)},
        "say": "恢复状态为估计，近期记录与预约可分别查看。",
    }


def _known_point(key):
    if key not in points.ALL:
        raise ledger.RuleError("invalid_point", "找不到这个点位", point=key)


def _baseline(patient, args):
    key = args["point"]
    _known_point(key)
    return {"data": {**wm.baseline({"patient": patient, "point": key}, now=clock.real.now()), "estimate": True},
            "say": "这是按已有记录算出的估计。"}


def _peers(patient, args):
    key = args.get("point", "x_pads")
    _known_point(key)
    return {"data": {**wm.peers({"patient": patient}, now=clock.real.now()), "requested_point": key, "estimate": True},
            "say": "同伴比较为估计。"}


def _curves(result):
    quantiles = result["quantiles"]
    return {key: quantiles[key] for key in ("p50", "p10", "p90")}


def _forecast(patient, args):
    req = {"patient": patient, "weeks": args.get("weeks", 16), "n": 1000, "stream": False}
    sets = args.get("pfmt_sets_per_day")
    scenario = {"pfmt_sets_per_day": sets} if sets is not None else None
    compare = scenario is not None and args.get("compare_current", True)
    now = clock.real.now()
    current = wm.predict({**req, "scenario": None}, now=now) if compare else None
    result = wm.predict({**req, "scenario": scenario}, now=now)
    reference = current if current is not None else result
    chart = {"weeks": reference["quantiles"]["weeks"], "current": _curves(reference), "goal_line": 1,
             "start": reference["start"], "note": "估计"}
    if scenario is not None:
        chart["scenario"] = {"label": f"每天 {sets} 组", **_curves(result)}
    card = store.create_card(patient, "chart.recovery", "恢复推演", chart)
    if scenario is not None:
        event = ledger.forecast_event(patient, "what_if")
        event["source"] = "app"
        event["data"]["scenario"] = scenario
        bus.publish(event)
    data = {"estimate": True, "scenario": scenario, "weeks": req["weeks"], "n": result.get("n", req["n"]),
            "start": result["start"], "goal": result["goal"]}
    if current is not None:
        data["current_goal"] = current["goal"]
    say = "这是基于现有记录的恢复估计。每个人的恢复速度会有变化。"
    if source := result["start"].get("lab_input"):
        say += f"漏尿量使用 {source['observed_at'][:10]} 的{source['source_label']}记录。"
    return {"data": data, "card": card, "say": say}


# The rules identify reported warning signs without assigning a diagnosis.
URGENT = (
    (r"血尿|尿血|尿里有血|尿液带血|小便带血|小便有血|尿中带血|尿中有血|尿里有血块|尿液.*鲜红|hematuria", "肉眼看到尿中有血需要尽快当面评估。"),
    (r"尿潴留|尿不出来|尿不出|排不出尿|完全排不了尿|无法排尿|不能排尿|unable to urinate", "完全排不出尿需要尽快处理。"),
    (r"剧烈腹痛|腹痛剧烈|腹痛难忍|肚子.{0,5}(?:剧痛|疼得厉害)|severe abdominal pain", "突然或剧烈的腹痛需要当面评估。"),
    (r"(?:注射|打针|针眼).{0,16}(?:化脓|流脓|有脓|红肿.{0,5}加重)", "注射处流脓或红肿加重需要及时检查。"),
    (r"呼吸困难|喘不上气|胸痛|意识不清|昏厥|昏倒", "呼吸困难、胸痛或意识改变需要紧急评估。"),
)
CONTACT = (
    (r"发热|发烧|体温|寒战", "持续发热、寒战或体温不明时，需要请医护人员评估。"),
    (r"尿痛|尿急|灼痛|烧灼|红肿|伤口|头晕|持续|加重", "症状持续或加重时，医护人员可以核对病情和用药。"),
)
TEMP = re.compile(r"(?<![\d.])(3[5-9]|4[0-3])(?:(?:[.．]|度)(\d+))?(?:\s*(?:℃|°\s*[Cc]?|度))?(?![\d.])")


def _reported(pattern, text):
    for match in re.finditer(pattern, text, re.IGNORECASE):
        clause = re.split(r"[，。；、,.;]|但是|不过|但|没有|不伴", text[:match.end()])
        if re.search(r"(?:没有|未见|无|否认)\s*(?:明显)?$", text[max(0, match.start() - 7):match.start()]):
            continue
        if clause[-1]:
            return True
    return False


def _triage(patient, args):
    symptom = args["symptom"].strip()
    if not symptom:
        raise ledger.RuleError("invalid_argument", "请描述现在的症状")
    context = re.search(r"体温|发[热烧]|高烧|℃|°|\d度", symptom)
    temperatures = [float(f"{m[1]}.{m[2] or 0}") for m in TEMP.finditer(symptom)] if context else []
    reasons = [basis for pattern, basis in URGENT if _reported(pattern, symptom)]
    if any(value >= 38.5 for value in temperatures):
        reasons.insert(0, "本次报告的体温达到 38.5 ℃，需要及时评估。")
    if reasons:
        action, say = "go_now", "请马上就医。"
    else:
        reasons = [basis for pattern, basis in CONTACT if _reported(pattern, symptom)]
        if not reasons and re.search(r"轻微|短暂|已经缓解|已经好了", symptom):
            action, say = "self_care", "可以先观察变化。症状持续、复发或加重时，请联系门诊。"
            reasons = ["报告的症状较轻或已经缓解，可以继续留意变化。"]
        else:
            action, say = "call_clinic", "请联系门诊，由医护人员评估。"
            if not reasons:
                reasons = ["现有描述不足以判断，门诊可以进一步询问和评估。"]
    return {"data": {"action": action, "reasons": reasons, "since": args.get("since")}, "say": say}


HANDLERS = {
    "checkin": _checkin, "scale_due": _scale_due, "scale_submit": _scale_submit, "status_read": _state,
    "forecast": _forecast, "baseline": _baseline, "peers_compare": _peers, "symptom_triage": _triage,
}
