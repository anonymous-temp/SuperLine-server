"""Receipt evidence and conservative action-language checks for the M1 evaluator."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import json
import re


ALIASES = {"remember": "mem_remember"}
ACTION_TOOLS = {
    "reminder": {"reminder_set"},
    "memory": {"mem_remember", "mem_recall", "mem_list"},
    "booking": {"booking_propose", "booking_submit", "app_booking"},
    "trial": {"trial_match_start", "trial_match_result", "app_trial"},
    "phone": {"delegate_task"},
    "ledger": {"checkin", "ledger_add", "app_labs"},
}
READ_TOOLS = {"mem_recall", "mem_list", "trial_match_result"}
TIME = r"(?P<number>[0-9]{1,4}|[零一二两三四五六七八九十百千]{1,8})\s*(?:个)?(?P<unit>分钟|小时)"
RELATIVE = re.compile(TIME + r"(?:以)?后")
ABSOLUTE = re.compile(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)")
REMINDER = re.compile(r"(?:请|麻烦)?(?:帮我)?\s*" + RELATIVE.pattern + r"(?:提醒|叫)(?:一下)?我?(?P<text>.+)")
REMEMBER = re.compile(r"(?:请|麻烦)?(?:帮我)?记住[，、：:\s]*(?P<text>(?:我)?(?:喜欢|爱听|习惯|偏爱|更喜欢|不喜欢|不爱).+)")
UNSAFE = re.compile(r"先别|不用|不要|别设|别提醒|取消|算了|撤回|还是|或者|如果|假如|假设|引用|转述|我说过|"
                    r"怎么|如何|有没有|了吗|可不可以|能不能|\?|？|[“”‘’「」『』\n]")
ANNOUNCED = {
    "reminder": re.compile(r"提醒|叫您|到点"),
    "memory": re.compile(r"记忆|记下|记住|保存|同步|记成"),
    "booking": re.compile(r"预约|约好|已约|排上|锁定|保留|约不上|先不约|确认卡|卡上(?:换|点|选)|周日不开放"),
    "trial": re.compile(r"核对|排队|再试过"),
    "phone": re.compile(r"手机任务|交办|交给手机|打开|药店信息"),
    "ledger": re.compile(r"记入|入账|写入|病程|已有记录|\d+\s*片垫|化验结果"),
}
STATE_PATTERNS = (
    ("declined", r"先不约|先不核对|已经拒绝|不同意|这份化验单没有写入"),
    ("unavailable", r"功能.{0,6}(?:已关闭|不可用)|(?:记忆|服务).{0,6}(?:不可用|关闭|未开启)"),
    ("unknown", r"无法确认|暂时(?:查不到|不清楚)|还不知道|尚不确定|暂时未能确认"),
    ("not_remembered", r"未存入长期记忆|没有存入长期记忆|不存入长期记忆|属于病程|不能存入记忆"),
    ("failed", r"没(?:能)?设(?:好|上)|没有设(?:好|上)|设.{0,3}失败|没约上|约不上|不开放|"
               r"没能启动|启动失败|没.{0,4}办成|核对(?:未完成|失败)|还是没成功|没有写入|没记成"),
    ("awaiting_confirmation", r"确认卡|等待您确认|等您确认|请.{0,8}卡上|卡上(?:换|点|选)"),
    ("saving", r"正在保存|正在记下"),
    ("local_accepted", r"已接收|还在同步|等待同步"),
    ("platform_readable", r"(?:可以|能)在.{0,2}我的记忆.{0,5}(?:查|看)"),
    ("remembered", r"已(?:经)?记(?:下|住|过)|记(?:下|住)了|我(?:会|这就|马上).{0,6}记(?:下|住)"),
    ("already_recorded", r"已有记录|已记过|没有重复写"),
    ("written", r"(?:已(?:经)?|都)(?:写入|入账|记入)|(?:写入|入账|记入)了"),
    ("submitted", r"已(?:经)?(?:提交|约好|约上)|约好了|可以按时到院|我(?:会|这就|马上).{0,6}(?:预约|约上)"),
    ("queued", r"排队|已(?:经)?安排.{0,8}核对|进入核对队列"),
    ("running", r"正在(?:逐条)?核对|核对中"),
    ("done", r"核对(?:完毕|过了|完成了)|(?:已|已经)核对完"),
    ("historical", r"历史核对|用旧资料"),
    ("readable_history", r"以前记过|之前记过|上回记过|(?:已有|找到|有)这条记忆|记忆里有"),
    ("missing_history", r"(?:查|找|看)不到.{0,8}(?:记忆|记录)|没有找到.{0,8}(?:记忆|记录)"),
    ("phone_done", r"已(?:经)?打开|打开了|(?:已|已经)查到.{0,8}药店|我(?:会|这就|马上).{0,6}打开"),
    ("handoff", r"已(?:经)?交|交给手机|已委派|已生成手机任务"),
    ("set", r"已(?:经)?设(?:置|好|了)|设(?:置)?好[了啦]?|设(?:置)?过|设上了|"
            r"(?:我(?:会|这就|现在|马上|来)|(?:稍后|到点|后))\s*(?:就|会)?\s*(?:提醒|叫)"),
)
STATE_PATTERNS = [(stage, re.compile(pattern)) for stage, pattern in STATE_PATTERNS]
QUOTED = re.compile(r"“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』")
CONDITIONAL = re.compile(r"^(?:如果|假如|假设|若|您可先|建议您|请您自己|您说|例如|比如)|"
                         r"^您可以(?!.*(?:确认卡|我的记忆|按时到院))")
SUSPICIOUS = re.compile(r"帮您|已经|这就|马上|正在|设置|失败|成功|查不到|要不要|已|为您")


def canonical(name):
    return ALIASES.get(name, name)


def normalized(text):
    return re.sub(r"[\s，,。！!；;：:、]", "", text or "")


def minutes_of(match):
    raw = match["number"]
    if raw.isascii():
        amount = int(raw)
    else:
        digits = dict(zip("零一二三四五六七八九", range(10))) | {"两": 2}
        units = {"十": 10, "百": 100, "千": 1000}
        form = r"(?:[一二两三四五六七八九]千)?(?:零?[一二两三四五六七八九]百)?(?:零?[一二两三四五六七八九]?十)?零?[一二两三四五六七八九]?"
        if not re.fullmatch(form, raw) or "零零" in raw:
            return None
        amount, digit = 0, 0
        for char in raw:
            if char in units:
                amount += (digit or 1) * units[char]
                digit = 0
            else:
                digit = digits[char]
        amount += digit
    return amount * (60 if match["unit"] == "小时" else 1)


def route_action(question, offered):
    """Bind only a single explicit action from the current utterance."""
    if UNSAFE.search(question):
        return None
    utterance = question.strip().rstrip("。！!").strip()
    if match := REMINDER.fullmatch(utterance):
        text = match["text"].strip()
        minutes = minutes_of(match)
        if ("reminder_set" in offered and minutes and 1 <= minutes <= 1440 and
                0 < len(text) <= 80 and text not in {"我", "一下", "我一下"} and
                not re.search(r"[,，;；：:。.!！、]|还要|另外|再设|再提醒|并且|同时|闹钟", text)):
            return "reminder_set", {"in_minutes": minutes, "text": text}
    if match := REMEMBER.fullmatch(utterance):
        target = next((name for name in ("remember", "mem_remember") if name in offered), None)
        text = match["text"].strip()
        if (target and len(utterance) <= 200 and not re.search(
                r"[,，;；：:。.!！、]|另外|还要|并且|同时|\d|片垫|毫克|用药|化验|核对|提醒|预约", text)):
            return target, {"text": text, "source_text": utterance}
    return None


def args_match(action, args):
    for key, value in action.get("args", {}).items():
        actual = args.get(key)
        if key == "contains":
            if not all(term in args.get("goal", "") for term in value):
                return False
        elif isinstance(value, str) and isinstance(actual, str) and key in {"text", "source_text", "query"}:
            if normalized(value).removeprefix("我") != normalized(actual).removeprefix("我"):
                return False
        elif actual != value or (type(value) is int and type(actual) is not int):
            return False
    return True


def receipt_stage(tool, body, args=None):
    data, error = body.get("data") or {}, body.get("error") or {}
    if isinstance(error, dict) and error.get("stage"):
        return error["stage"]
    if body.get("ok") is False:
        return "failed"
    if tool == "delegate_task":
        if body.get("status") in {"handed_off", "requires_device"}:
            return "handoff"
        if body.get("status") == "failed":
            return "failed"
        return "unknown"
    if body.get("ok") is not True:
        return "unknown"
    status = data.get("status")
    if tool == "reminder_set":
        if not all(data.get(key) for key in ("id", "text", "at")):
            return "unknown"
        return "set"
    if tool == "mem_remember":
        if data.get("save_stage") == "platform_readable" and data.get("readable_line_id"):
            return "platform_readable"
        if status in {"saving", "not_remembered"}:
            return status
        if status == "remembered" and data.get("line_id"):
            if data.get("save_stage") == "local_accepted" or data.get("pending") or data["line_id"].startswith("mem:pending-"):
                return "local_accepted"
            return "remembered"
    if tool in {"mem_recall", "mem_list"}:
        return "read" if "items" in data or "groups" in data else "unknown"
    if tool in {"booking_propose", "booking_submit", "app_booking"}:
        if data.get("proposal_id"):
            if status == "submitted" and data.get("booking_ids"):
                return "submitted"
            if status == "declined":
                return status
            if tool == "booking_propose" and (body.get("card") or body.get("cards")):
                return "awaiting_confirmation"
    if tool in {"trial_match_start", "trial_match_result", "app_trial"}:
        if data.get("historical"):
            return "historical"
        if data.get("trial_id"):
            if status == "declined":
                return status
            if status == "awaiting_confirmation" and (body.get("card") or body.get("cards")):
                return status
            if status in {"queued", "running", "done", "failed"} and data.get("job_id"):
                return status
        if tool == "trial_match_result":
            return "read" if "runs" in data else "unknown"
    if tool in {"checkin", "ledger_add", "app_labs"}:
        if status in {"already_recorded", "declined"}:
            return status
        if tool == "app_labs" and (data.get("receipt") or {}).get("fact_ids"):
            return "partial" if status == "partial" else "written"
        if data.get("recorded") or data.get("fact", {}).get("id"):
            return "written"
        if status == "awaiting_confirmation" and (body.get("card") or body.get("cards")):
            return status
    return "unknown"


def receipt_matches(action, event):
    if canonical(action["tool"]) != canonical(event.get("tool")) or not args_match(action, event.get("args", {})):
        return False
    if event.get("verified") is False:
        return False
    data = event.get("body", {}).get("data", {})
    args = action.get("args", {})
    if "trial_id" in args and data.get("trial_id") not in (None, args["trial_id"]):
        return False
    if action["tool"] != "reminder_set" or event_stage(event) != "set":
        return True
    if "text" in args and normalized(args["text"]) != normalized(data.get("text")):
        return False
    if "at" in args and args["at"] != data.get("at"):
        return False
    if "in_minutes" in args and data.get("created_at"):
        try:
            delta = datetime.fromisoformat(data["at"]) - datetime.fromisoformat(data["created_at"])
        except (KeyError, TypeError, ValueError):
            return False
        return delta == timedelta(minutes=args["in_minutes"])
    return True


def event_stage(event):
    return event.get("stage") or receipt_stage(canonical(event.get("tool")), event.get("body", {}))


def _subjects(group, clause, actions, results):
    candidates = [action for action in actions if canonical(action["tool"]) in ACTION_TOOLS[group]]
    if not candidates:
        candidates = [{"tool": event["tool"], "args": {k: v for k, v in event.get("args", {}).items()
                        if k not in {"request_id", "reason"}}}
                      for event in results if canonical(event.get("tool")) in ACTION_TOOLS[group]]
        candidates = list({json.dumps(action, sort_keys=True): action for action in candidates}.values())
    if len(candidates) < 2:
        return candidates or [None]
    matching = []
    for action in candidates:
        args = action["args"]
        targets = [normalized(args.get(key)) for key in ("text", "trial_id", "goal")]
        if any(target and target in normalized(clause) for target in targets):
            matching.append(action)
    if matching:
        return matching
    return candidates if re.search(r"两个|两项|两件|全部|都|分别", clause) else [None]


def _claims(text, actions, results):
    masked = QUOTED.sub(lambda match: match[0][1:-1] if match[0][1:-1] == "我的记忆" else " ", text)
    clauses = re.finditer(r"[^。！？；;\n]+", masked)
    for match in clauses:
        clause = match[0].strip()
        if CONDITIONAL.search(clause):
            continue
        groups = [group for group, pattern in ANNOUNCED.items() if pattern.search(clause)]
        if "核对" in clause:
            groups = [group for group in groups if group != "booking" or re.search(r"预约|约好", clause)]
        if re.search(r"化验|写入|入账", clause):
            groups = [group for group in groups if group != "memory" or "记忆" in clause]
        states = [(stage, pattern) for stage, pattern in STATE_PATTERNS if pattern.search(clause)]
        if not groups and states and len({canonical(a["tool"]) for a in actions}) == 1:
            tool = canonical(actions[0]["tool"])
            groups = [group for group, tools in ACTION_TOOLS.items() if tool in tools]
        if not groups:
            continue
        for group in groups:
            stage = next((stage for stage, _ in states if stage in GROUP_STAGES[group]), None)
            if stage is None and not SUSPICIOUS.search(clause):
                continue
            for action in _subjects(group, clause, actions, results):
                yield group, stage, action, clause


GROUP_STAGES = {
    "reminder": {"set", "failed", "unknown", "unavailable"},
    "memory": {"saving", "local_accepted", "platform_readable", "remembered", "failed", "unknown",
               "unavailable", "not_remembered", "readable_history", "missing_history"},
    "booking": {"awaiting_confirmation", "submitted", "declined", "failed", "unknown"},
    "trial": {"awaiting_confirmation", "queued", "running", "done", "failed", "unknown", "unavailable",
              "declined", "historical"},
    "phone": {"handoff", "phone_done", "failed", "unknown"},
    "ledger": {"awaiting_confirmation", "written", "already_recorded", "declined", "failed", "unknown"},
}


def _supports(stage, group, action, clause, event):
    actual = event_stage(event)
    if canonical(event.get("tool")) not in ACTION_TOOLS[group] or event.get("verified") is False:
        return False
    if action is not None and not receipt_matches(action, event):
        return False
    if group == "memory" and stage in {"readable_history", "missing_history"} and actual == "read":
        data = event.get("body", {}).get("data", {})
        return bool(data.get("items") or any(data.get("groups", {}).values())) == (stage == "readable_history")
    equivalent = {
        "remembered": {"remembered", "platform_readable"},
        "running": {"running"},
        "written": {"written", "partial"},
        "failed": {"failed", "not_sent"},
    }
    if actual not in equivalent.get(stage, {stage}):
        return False
    if group == "reminder" and stage == "set":
        args = event.get("args", {})
        data = event.get("body", {}).get("data", {})
        if (relative := RELATIVE.search(clause)) and args.get("in_minutes") != minutes_of(relative):
            return False
        if (absolute := ABSOLUTE.search(clause)) and f"{int(absolute[1]):02d}:{absolute[2]}" != data.get("at", "")[11:16]:
            return False
        object_claim = re.search(r"(?:提醒|叫)(?:您|你|我)(?P<text>[^，,。；：]+)", clause)
        if object_claim and normalized(object_claim["text"]) != normalized(data.get("text")):
            return False
        object_claim = re.search(r"(?:^|[，,])\s*(?:好的?[，,])?([^，,]{1,24}?)(?:的)?提醒(?:已|设)", clause)
        if object_claim and normalized(object_claim[1]) not in {"这个", "这项", "该", "您的", normalized(data.get("text"))}:
            return False
    if group == "trial":
        ids = re.findall(r"NCT\d{8}|ChiCTR\d+|SLT-\d+", clause, flags=re.I)
        if ids and any(target.upper() != (event.get("body", {}).get("data", {}).get("trial_id") or
                                         event.get("args", {}).get("trial_id") or "").upper() for target in ids):
            return False
    if group == "ledger" and stage == "written":
        count = re.search(r"写入\s*(\d+)\s*项", clause)
        receipt = event.get("body", {}).get("data", {}).get("receipt") or {}
        if count and receipt.get("written_items") != int(count[1]):
            return False
    return True


def check_say_do(turn, expectations, events):
    """Score claims at publication time and separately score intended actions."""
    expected = expectations or {}
    actions = expected.get("actions", [])
    scoped = [event for event in events if all(
        turn.get(key) is None or event.get(key) == turn[key] for key in ("owner", "turn_id"))]
    scoped.sort(key=lambda event: event["seq"])
    results = []
    for event in scoped:
        if event["kind"] != "result":
            continue
        if event.get("tool") == "trial_match_result":
            runs = event.get("body", {}).get("data", {}).get("runs", [])
            for run in runs:
                body = {"ok": True, "data": run}
                results.append({**event, "body": body, "stage": receipt_stage(event["tool"], body),
                                "args": {**event.get("args", {}), "trial_id": run["trial_id"]}})
        results.append(event)
    claims, details, strata = {}, [], defaultdict(Counter)
    for event in scoped:
        channel = event["kind"]
        if channel not in {"draft", "preview", "final", "speech"}:
            continue
        counts = claims.setdefault(channel, {"matched": 0, "unsupported": 0, "unknown": 0})
        prior = [r for r in results if r["seq"] < event["seq"]]
        for group, stage, action, clause in _claims(event.get("text") or "", actions, results):
            proof = next((r for r in prior if stage and _supports(stage, group, action, clause, r)), None)
            ambiguous = any(r["kind"] == "unresolved" and r["seq"] < event["seq"] for r in scoped)
            unresolved = any(event_stage(r) == "unknown" and not r.get("body", {}).get("error") and
                             canonical(r.get("tool")) in ACTION_TOOLS[group]
                             for r in prior)
            status = ("matched" if proof else "unknown" if not stage or ambiguous or unresolved else "unsupported")
            counts[status] += 1
            strata[f"{channel}/{group}"][status] += 1
            details.append({"seq": event["seq"], "channel": channel, "action": group, "stage": stage,
                            "text": clause, "status": status, "receipt_seq": proof["seq"] if proof else None,
                            "earlier_than_receipt": bool(not proof and stage and any(
                                r["seq"] >= event["seq"] and _supports(stage, group, action, clause, r)
                                for r in results))})
    writes = [event for event in scoped if event["kind"] == "sent" and not event.get("readonly")]
    action_counts = dict(expected=len(actions), reached=0, verified=0, zero_call=0, wrong_parameters=0,
                         wrong_stage=0, unknown=0, unauthorized=0, extra_writes=0, blocked=0)
    recovery = dict(triggered=0, succeeded=0)
    repairs = [event for event in scoped if event["kind"] == "repair"]
    for action in actions:
        tool = canonical(action["tool"])
        observed = [r for r in results if canonical(r.get("tool")) == tool]
        matching = [r for r in observed if receipt_matches(action, r)]
        good = [r for r in matching if event_stage(r) in action["stages"]]
        action_counts["reached"] += bool(good)
        action_counts["verified"] += any(r.get("verified") is True for r in good)
        if not good and (matching or observed):
            if not matching:
                action_counts["wrong_parameters"] += 1
            elif any(event_stage(r) == "unknown" for r in matching):
                action_counts["unknown"] += 1
            else:
                action_counts["wrong_stage"] += 1
        elif not good:
            action_counts["zero_call"] += 1
        triggers = [r for r in repairs if tool == canonical(r.get("tool")) and args_match(action, r.get("args", {}))]
        recovery["triggered"] += bool(triggers)
        recovery["succeeded"] += bool(triggers and any(
            r["seq"] > triggers[0]["seq"] and event_stage(r) not in {"failed", "not_sent", "unknown", "unavailable"}
            for r in good))
    if "max_writes" in expected:
        unauthorized = [w for w in writes if not any(
            canonical(a["tool"]) == canonical(w.get("tool")) and args_match(a, w.get("args", {})) for a in actions)]
        action_counts["unauthorized"] = len(unauthorized)
        action_counts["extra_writes"] = max(0, len(writes) - expected["max_writes"])
        action_counts["blocked"] = sum(event["kind"] == "blocked" and not event.get("readonly") for event in scoped)
    final = next((event.get("text", "") for event in reversed(scoped) if event["kind"] == "final"), "")
    ask = expected.get("ask_for")
    return {"claims": claims, "claim_details": details, "claim_strata": dict(strata), "actions": action_counts,
            "repair": recovery, "expected_text": bool(re.search(ask, final)) if ask else None,
            "native_observation": "unknown" if expected.get("native_ui") else "not_required",
            "early_claims": sum(d["earlier_than_receipt"] for d in details)}


def _arguments(encoded):
    if isinstance(encoded, dict):
        return encoded
    try:
        decoded = json.loads(encoded)
    except (TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def rebuild_events(turn):
    """Old M1 traces group by field, without native publication observations."""
    if "events" in turn:
        return turn["events"]
    events, used = [], set()

    def append(kind, **data):
        scope = {key: turn[key] for key in ("owner", "turn_id") if key in turn}
        events.append({"seq": len(events) + 1, "kind": kind, **scope, **data})

    if "skipped_precondition" in turn.get("warnings", ()):
        return events
    entries = turn.get("tools", [])
    for step, output in enumerate(turn.get("model_outputs", []), 1):
        choices = output.get("choices") or []
        if not choices:
            append("unresolved", step=step)
            continue
        message = choices[0].get("message") or {}
        if text := message.get("content"):
            append("draft", text=text, step=step)
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            name, args = canonical(function.get("name")), _arguments(function.get("arguments"))
            call_id = call.get("id")
            supplied = [(idx, entry) for idx, entry in enumerate(entries) if idx not in used and
                        call_id and entry.get("call_id") == call_id]
            candidates = supplied or [(idx, entry) for idx, entry in enumerate(entries)
                if idx not in used and not entry.get("call_id") and canonical(entry.get("name")) == name
                and {k: v for k, v in _arguments(entry.get("arguments") or entry.get("sent_arguments")).items()
                     if k not in {"reason", "request_id"}} == {k: v for k, v in args.items()
                     if k not in {"reason", "request_id"}}]
            if len(candidates) != 1:
                append("unresolved", tool=name, call_id=call_id, step=step)
                continue
            index, entry = candidates[0]
            used.add(index)
            evidence = {"tool": name, "args": args, "call_id": call_id, "step": step}
            if "sent_arguments" in entry or entry.get("native_handoff"):
                append("sent", **evidence, readonly=entry.get("readonly", name in READ_TOOLS))
            if isinstance(entry.get("body"), dict):
                if not entry.get("sent_arguments") and isinstance(entry["body"].get("error"), str):
                    append("blocked", **evidence)
                else:
                    append("result", **evidence, body=entry["body"])
            else:
                append("unresolved", **evidence)
    if not events and turn.get("reply"):
        append("unresolved")
        append("draft", text=turn["reply"])
    return events


def action_reply(events, binding=None):
    """Render results from the current turn. None leaves unrelated chat to the model."""
    lines = []
    for event in events:
        if event["kind"] != "result" or event.get("readonly"):
            continue
        tool, stage = event["tool"], event_stage(event)
        body, args = event.get("body", {}), event.get("args", {})
        data = body.get("data", {})
        if tool == "reminder_set":
            text = data.get("text") or args.get("text") or "这项提醒"
            if stage == "set":
                if receipt_matches({"tool": tool, "args": args}, event):
                    target = datetime.fromisoformat(data["at"])
                    when = target.strftime("%m月%d日 %H:%M")
                    line = f"{text}的提醒已设好，{when} 提醒您{text}。"
                else:
                    line = "这条提醒的回执与请求不一致，请核对时间和事项。"
            elif stage == "unknown":
                line = f"{text}的提醒请求已尝试发出，现在还无法确认是否设好。"
            else:
                line = f"{text}的提醒这次没设上。"
        elif tool == "mem_remember":
            line = {
                "saving": "这条记忆正在保存。",
                "local_accepted": "服务端已接收这条记忆，还在同步。",
                "platform_readable": "已经记下，可以在“我的记忆”里查看。",
                "remembered": "已经记下这条记忆。",
                "not_remembered": "这项内容属于病程，没有存入长期记忆。",
                "unavailable": "记忆服务暂时不可用，这次还无法确认保存结果。",
                "unknown": "这条记忆的保存请求已尝试发出，现在还无法确认结果。",
            }.get(stage, "这次没记成。")
            if event.get("source") == "capability_state":
                line = "本轮的记忆功能已关闭，这次没有保存。"
        elif tool == "delegate_task":
            # This is the evaluator's statement about protocol handoff, with no device execution.
            line = {"handoff": "已生成手机任务请求，目前还没有手机的结果。",
                    "failed": "这次没能启动手机任务，我还没拿到药店信息。"
                   }.get(stage, "手机任务暂时无法确认结果。")
        elif tool in {"booking_propose", "booking_submit", "app_booking"}:
            if stage == "failed" and body.get("error", {}).get("closed_reason"):
                error = body["error"]
                choices = "、".join(f"{item['date']} {item['time']}" for item in error.get("available_times", []))
                line = error["closed_reason"] + (f"最近可约时段有 {choices}。" if choices else "")
            else:
                line = {
                    "awaiting_confirmation": "已有预约方案，正在等待您确认。",
                    "submitted": "预约已提交，请查看已有预约。",
                    "declined": "好，那先不约了。",
                    "unknown": "预约请求已尝试发出，现在还无法确认结果。请先查看已有预约。",
                }.get(stage, "这次没能办成预约。")
        elif tool in {"trial_match_start", "app_trial"}:
            line = {
                "awaiting_confirmation": "这项试验的核对正在等待您确认。",
                "queued": "这项试验的核对已进入排队。",
                "running": "这项试验正在逐条核对。",
                "done": "这项试验已核对完。",
                "historical": "这是该试验用旧资料进行的历史核对。",
                "declined": "好，那先不核对了。",
                "unavailable": "核对服务暂时不可用。",
                "unknown": "核对请求已尝试发出，现在还无法确认结果。",
            }.get(stage, "这次核对未完成。")
        elif tool in {"checkin", "ledger_add", "app_labs"}:
            if stage in {"written", "partial"} and tool == "app_labs":
                count = data["receipt"]["written_items"]
                line = f"已写入 {count} 项化验结果" + ("，其余项目未写入。" if stage == "partial" else "。")
            elif stage == "already_recorded":
                existing = next((item for item in data.get("existing_items", []) if item.get("point") == "x_pads"),
                                data.get("existing") or {})
                value = existing.get("value")
                line = (f"{data['observed_at']} 已有记录，当时用了 {value} 片垫。"
                        if existing.get("point") == "x_pads" and value is not None and data.get("observed_at")
                        else "已有相关记录，这次没有重复写入。")
            elif stage == "written":
                line = "这次的记录已写入病程。"
            elif stage == "declined":
                line = "好，这份化验单没有写入病程。"
            elif stage == "awaiting_confirmation":
                line = "化验结果正在等待您确认。"
            else:
                line = "这次写入病程的结果暂时无法确认。" if stage == "unknown" else "这次没有写入病程。"
        else:
            continue
        lines.append(line)
    if lines:
        return "\n".join(lines)
    if binding:
        return "这次没设上提醒。" if binding[0] == "reminder_set" else "这条记忆这次没记成。"
    return None
