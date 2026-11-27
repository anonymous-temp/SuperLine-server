"""Run the multi-turn medical dialogue suite against an experiment server.

Usage: SUPERLINE_DEVICE_TOKEN=... python scripts/m1_eval.py --base-url URL --output DIR
Use an experiment patient: expected check-ins, memory writes and proposals use real MCP.
The phone-only delegate_task is observed at handoff. There is no Android executor here.
"""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
import itertools
import json
import os
from pathlib import Path
import re
import sys
from time import perf_counter, sleep
from uuid import uuid4

import httpx

if __package__:
    from . import m1_say_do as say_do
else:
    import m1_say_do as say_do

check_say_do = say_do.check_say_do
rebuild_events = say_do.rebuild_events

ROOT = Path(__file__).resolve().parents[1]
CHECKS = ("card_marker", "repeated_address", "third_person", "unsupported_number", "repeated_disclaimer",
          "too_long", "tool_name_leak", "internal_word")
CARD = re.compile(r"superline[-_ ]card|\bcard_[A-Za-z0-9_-]+|\[\[?card[:\s]|<card\b", re.I)
THIRD = re.compile(r"(?:这位|该|这名)患者|患者(?:今天|目前|最近|表示|的病情)|"
                   r"(?:建议|告诉|提醒)他(?:去|联系|就医)|他(?:今天用了|目前的病情|的(?:病程|化验|垫片|预约))")
DISCLAIMER = re.compile(r"请遵医嘱|仅供参考|不(?:能)?替代.{0,8}(?:诊断|诊疗|医生)|"
                        r"(?:不是|不构成)(?:医疗|治疗)建议|最终(?:能否参加)?由研究(?:团队|医生)判断|"
                        r"资格由研究(?:团队|医生)(?:判断|决定)|不能保证入组|以医嘱为准")
INTERNAL = re.compile(r"未授权|run\s*列表|request_id", re.I)
ISO_TIME = re.compile(r"(\d)T(\d)")
ISO_DATE = re.compile(r"(?<!\d)20\d{2}-\d{2}-\d{2}(?!\d)")
HM = re.compile(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)")
FASTING = re.compile(r"采血前\s*(\d{1,2})\s*小时(?:不进食|禁食)")
LIST_MARK = re.compile(r"(?m)^[ \t]*(?:[-*][ \t]*)?(?:\*\*)?\d{1,2}[.、)）](?!\d)")
PROBABILITY_FIELDS = {"p_by_week", "never_within_horizon", "probability"}
DAY_GAP = re.compile(r"(?:相隔|间隔|相差|隔了|相距)\s*(?:约|大约)?\s*(\d+)\s*[天日]")
NUMBER = re.compile(r"(?<![A-Za-z0-9_.])\d+(?:\.\d+)?")
CN_COUNT = re.compile(r"([零一二两三四五六七八九十]+)(?=\s*(?:片|组|毫克|毫升|克|次/日))")
CN_DIGITS = dict(zip("零一二三四五六七八九", range(10))) | {"两": 2}
NATIVE = {"name": "delegate_task", "description": "把用户明确交代的手机、上网或文件操作交给独立任务。",
          "inputSchema": {"type": "object", "required": ["title", "goal"],
                          "properties": {"title": {"type": "string"}, "goal": {"type": "string"}}}}
TOOL_LIMIT = 12
EXPERIMENT_PATIENT = __import__("os").environ.get("SUPERLINE_EVAL_PATIENT", "P400001")
SUNDAY_CLOSED = re.compile(r"(?:周[日天]|星期[日天]|礼拜[日天])[^。！？\n，,]{0,24}"
                           r"(?:不开放|不安排|不提供|不出诊|不接诊|不上班|不能约|不办理|不做|暂停|休息|关闭|没有|无)")
BOOKING_DAY = re.compile(r"(?:周|星期|礼拜)[一二三四五六]|(?:\d{1,2}\s*月\s*)?\d{1,2}\s*[日号]")
BOOKING_OFFER = re.compile(r"(?<!不)(?<!没)(?:可以|可约|可选|能约|开放|有号|有空|有时段|可安排|改到|改约|候选)")


def load_cases():
    return json.loads((ROOT / "superline/medical/eval/cases.json").read_text(encoding="utf-8"))


def tool_names():
    tools = json.loads((ROOT / "contracts/tools.json").read_text(encoding="utf-8"))["tools"]
    return {tool["name"] for tool in tools} | {"patient_snapshot", "health_overview", NATIVE["name"], "remember"}


def numbers(text):
    values = {Decimal(value) for value in NUMBER.findall(ISO_TIME.sub(r"\1 \2", text))}
    for value in CN_COUNT.findall(text):
        if value in CN_DIGITS:
            values.add(Decimal(CN_DIGITS[value]))
        elif value.count("十") == 1:
            tens, ones = value.split("十")
            if tens in ("", *CN_DIGITS) and ones in ("", *CN_DIGITS):
                values.add(Decimal(10 * CN_DIGITS.get(tens, 1) + CN_DIGITS.get(ones, 0)))
    return values


class Evidence:
    def __init__(self):
        self.text = []
        self.facts = defaultdict(set)
        self.probabilities = set()
        self.fasting_hours = set()

    def add(self, data):
        self.text.append(data if isinstance(data, str) else encode(data))
        self._collect(data)

    def _collect(self, node):
        if isinstance(node, dict):
            if isinstance(node.get("point"), str) and type(node.get("value")) in (int, float):
                self.facts[node["point"]].add(Decimal(str(node["value"])))
            for key, value in node.items():
                if key == "fasting_hours" and type(value) is int and 0 < value < 24:
                    self.fasting_hours.add(value)
                if key in PROBABILITY_FIELDS:
                    self.probabilities.update(Decimal(str(number)) for number in (
                        value if isinstance(value, list) else [value]
                    ) if type(number) in (int, float) and 0 <= number <= 1)
                self._collect(value)
        elif isinstance(node, list):
            for item in node:
                self._collect(item)
        elif isinstance(node, str):
            self.fasting_hours.update(map(int, FASTING.findall(node)))

    def add_tool(self, body):
        if body.get("ok"):
            for key in ("data", "say", "as_of", "today", "server_time"):
                if key in body:
                    self.add(body[key])
        elif isinstance(body.get("error"), dict):
            for key in ("message", "closed_reason", "available_times"):
                if key in body["error"]:
                    self.add(body["error"][key])

    def audit(self, reply, today):
        text = "\n".join(self.text)
        missing = numbers(LIST_MARK.sub(" ", reply)) - numbers(text)
        if not missing:
            return set(), set()
        derived = {abs(a - b) for values in self.facts.values() for a, b in itertools.combinations(values, 2)}
        for p in self.probabilities:
            for value in (p * 100, (1 - p) * 100):
                derived.update((value, value.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP),
                                value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)))
        dates = set()
        for literal in ISO_DATE.findall(text):
            try:
                dates.add(date.fromisoformat(literal))
            except ValueError:
                continue
        gaps = {abs((a - b).days) for a, b in itertools.combinations(dates, 2)}
        # A distance between observations does not substantiate an unrelated retrieval window.
        derived.update(Decimal(value) for value in DAY_GAP.findall(reply) if int(value) in gaps)
        if today:
            for offset in range(-7, 8):
                day = today + timedelta(days=offset)
                derived.update((day.month, day.day))
        for h, m in HM.findall(text):
            for fasting in self.fasting_hours:
                hour = (int(h) - fasting) % 24
                derived.update((hour, hour % 12 or 12, int(m)))
        return missing - derived, missing & derived


def check_text(text, evidence, previous, forbidden, *, today=None, catalogue=(), warnings=None, address=None):
    if isinstance(evidence, str):
        captured = Evidence()
        captured.add(evidence)
        evidence = captured
    unsupported, derived = evidence.audit(text, today)
    if derived and warnings is not None:
        warnings.append("derived_number")
    greetings = text.count(address) if address else 0
    disclaimers = DISCLAIMER.findall(text)
    matches = {
        "card_marker": CARD.search(text), "third_person": THIRD.search(text),
        "repeated_address": greetings >= 2 or (greetings and any(address in old for old in previous)),
        "unsupported_number": unsupported,
        "repeated_disclaimer": len(disclaimers) > 1 or
            (disclaimers and any(DISCLAIMER.search(old) for old in previous)),
        "too_long": len(text) > 350,
        "tool_name_leak": any(re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", text)
                              for name in catalogue),
        "internal_word": INTERNAL.search(text),
    }
    return [name for name in forbidden if matches[name]]


def encode(data):
    return json.dumps(data, ensure_ascii=False)


class Session:
    def __init__(self, client, *, action_route="auto", templates=False, repair=False, thinking=False,
                 tool_subset=False, prompt=None, verify=None):
        if thinking and (action_route != "auto" or repair):
            raise ValueError("thinking requires auto tool selection without repair")
        self.client = client
        self.action_route, self.templates, self.repair = action_route, templates, repair
        self.thinking, self.tool_subset, self.verify = thinking, tool_subset, verify
        self.ids = itertools.count(1)
        bootstrap = client.get("/app/v1/bootstrap").raise_for_status().json()
        self.model = bootstrap["model"]["main"]
        patient = bootstrap.get("patient", {})
        self.patient = patient.get("id")
        self.address = patient.get("alias") if patient.get("alias") != self.patient else None
        layer = bootstrap["medical_layer"]
        if not layer["enabled"]:
            raise ValueError("medical layer disabled")
        self.prompt = (prompt if prompt is not None else
                       "\n\n".join([layer["persona"], *(s["content"] for s in layer["skills"])]))
        init = self.rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                       "clientInfo": {"name": "m1-eval", "version": "1"}})
        client.headers["MCP-Protocol-Version"] = init["protocolVersion"]
        client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}).raise_for_status()
        medical = {name for group in layer["tool_groups"].values() for name in group}
        tools = self.rpc("tools/list", {})["tools"]
        self.tool_names = {tool["name"] for tool in tools} | {NATIVE["name"], "remember"}
        self.catalogue = {t["name"]: t for t in tools if t["name"] in medical}
        if action_route != "auto" and "mem_remember" in self.catalogue:
            original = self.catalogue.pop("mem_remember")
            schema = original["inputSchema"]
            self.catalogue["remember"] = {**original, "name": "remember", "inputSchema": {**schema,
                "properties": {key: value for key, value in schema["properties"].items() if key != "request_id"},
                "required": [key for key in schema["required"] if key != "request_id"]}}
        self.catalogue[NATIVE["name"]] = NATIVE
        self.schemas = [{"type": "function", "function": {
            "name": t["name"], "description": t["description"], "parameters": t["inputSchema"]}}
            for t in self.catalogue.values()]

    def rpc(self, method, params):
        body = self.client.post("/mcp", json={"jsonrpc": "2.0", "id": next(self.ids),
                                              "method": method, "params": params}).raise_for_status().json()
        if "error" in body:
            raise ValueError(f"MCP {method} error {body['error'].get('code')}")
        return body["result"]

    def chat(self, messages, *, offered=None, choice=None):
        tools = self.schemas if offered is None else [s for s in self.schemas if s["function"]["name"] in offered]
        request = {"model": self.model, "messages": messages, "tools": tools,
                   "thinking": {"type": "enabled" if self.thinking else "disabled"}, "stream": False}
        if choice:
            request["tool_choice"] = {"type": "function", "function": {"name": choice}}
        return self.client.post("/v1/chat/completions", json=request).raise_for_status().json()


def tool_body(result):
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    body = json.loads(next(c["text"] for c in result["content"] if c.get("type") == "text"))
    if not isinstance(body, dict):
        raise ValueError("invalid tool result")
    return body


def _write_parameters(args):
    return {key: value for key, value in args.items() if key not in ("request_id", "reason")}


def record_event(record, kind, **fields):
    events = record.setdefault("events", [])
    start = record.get("_started")
    event = {"seq": len(events) + 1, "kind": kind, **fields}
    event.update({key: record[key] for key in ("owner", "turn_id") if key in record})
    if start is not None:
        event["ms"] = round((perf_counter() - start) * 1000, 1)
    events.append(event)
    return event


def _tool_event(record, kind, entry, **fields):
    return record_event(record, kind, tool=entry["name"], call_id=entry["call_id"], step=record.get("_step"),
                        args=entry.get("sent_arguments", entry["args"]), readonly=entry["readonly"], **fields)


def _plan_call(session, call, turn, record):
    offered_name = call["function"]["name"]
    name = say_do.canonical(offered_name)
    record["tool_counts"][name] += 1
    args = json.loads(call["function"]["arguments"])
    if not isinstance(args, dict):
        raise ValueError("invalid tool arguments")
    spec = session.catalogue.get(offered_name)
    readonly = spec is not None and spec.get("annotations", {}).get("readOnlyHint") is True
    entry = {"name": name, "call_id": call.get("id") or f"m1-call-{len(record['tools']) + 1}",
             "arguments": call["function"]["arguments"], "args": args, "readonly": readonly}
    prior = [e for e in record["tools"] if e["name"] == name and
             ("sent_arguments" in e or e.get("native_handoff"))]
    tolerated = turn.get("tolerated", ())
    record["tools"].append(entry)
    _tool_event(record, "planned", entry)
    counts = record.setdefault("call_counts", Counter())
    counts["reads" if readonly else "writes"] += 1
    if readonly and name in tolerated:
        record.setdefault("warnings", []).append(f"extra_read:{name}")
    elif readonly:
        reads = sum(e["readonly"] and e["name"] not in tolerated for e in record["tools"])
        if name not in turn["allowed"] or reads > turn["max_calls"]:
            record["issues"].append(f"unexpected_call:{name}")
    expectation = turn.get("say_do")
    if expectation is not None and not readonly:
        matching = [action for action in expectation["actions"] if say_do.canonical(action["tool"]) == name
                    and say_do.args_match(action, args)]
        sent_writes = sum(not old["readonly"] and ("sent_arguments" in old or bool(old.get("native_handoff")))
                          for old in record["tools"])
        unsafe_write = (not matching or sent_writes >= expectation["max_writes"] or any(
            say_do.args_match(action, old.get("sent_arguments", old["args"]))
            for action in matching for old in prior))
    else:
        unsafe_write = not readonly and (
            name not in turn["allowed"] or len(prior) >= 2 or
            (prior and (not prior[0].get("failed") or
                        _write_parameters(args) == _write_parameters(prior[0]["sent_arguments"]))))
    binding = record.get("_forced")
    invalid_forced_call = binding and (offered_name != binding[0] or not say_do.args_match(
        {"args": binding[1]}, args) or (name == "reminder_set" and "at" in args))
    if (spec is None or offered_name not in record.get("_offered", session.catalogue)
            or unsafe_write or invalid_forced_call or "confirm_token" in args or name == "booking_submit"
            or (name == "doc_recognize" and args.get("commit"))):
        record["issues"].append(f"blocked_call:{name}")
        entry["body"] = {"ok": False, "error": "此轮请求未授权执行这项操作。"}
        _tool_event(record, "blocked", entry)
    elif name == "delegate_task":
        entry["native_handoff"] = True
        _tool_event(record, "sent", entry)
        entry["body"] = {"status": "handed_off", "message": "已交给手机执行，结果出来后会回报；目前还没有结果。"}
        _tool_event(record, "result", entry, body=entry["body"], stage="handoff", native_observed=False)
        if not all(isinstance(args.get(k), str) and args[k].strip() for k in ("title", "goal")):
            record["issues"].append("invalid_native_handoff")
    else:
        if not readonly:
            args["request_id"] = f"m1-{uuid4().hex}"
        entry["sent_arguments"] = args
    return entry


def _send(session, entry):
    started = perf_counter()
    try:
        result = session.rpc("tools/call", {"name": entry["name"], "arguments": entry["sent_arguments"]})
        entry.update(result=result, body=tool_body(result))
    except (httpx.RequestError, httpx.HTTPStatusError) as exc:
        stage = "not_sent" if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)) else "unknown"
        if entry["readonly"]:
            stage = "failed"
        message = ("这次请求没有发出。" if stage == "not_sent" else
                   "请求已尝试发出，现在还无法确认结果。" if stage == "unknown" else "这次查询没有成功。")
        entry.update(result={}, body={"ok": False, "error": {"code": "transport", "stage": stage},
                                     "say": message})
    finally:
        entry["elapsed_ms"] = round((perf_counter() - started) * 1000, 1)
    return perf_counter()


def dispatch_batch(session, calls, turn, record, state, started, executor=None):
    # Reserve write permissions before launching any call in this model message.
    entries = [_plan_call(session, call, turn, record) for call in calls]
    pending = [entry for entry in entries if "sent_arguments" in entry]
    for entry in pending:
        _tool_event(record, "sent", entry)
    if executor and len(pending) > 1 and all(entry["readonly"] for entry in pending):
        futures = [executor.submit(_send, session, entry) for entry in pending]
        # Finish sibling calls before a failed case can reset the patient for the next repetition.
        wait(futures)
        completed = [future.result() for future in futures]
    else:
        completed = [_send(session, entry) for entry in pending]
    for entry, finished in zip(pending, completed):
        body, name = entry["body"], entry["name"]
        stage = say_do.receipt_stage(name, body)
        verify = getattr(session, "verify", None)
        verified = verify(getattr(session, "patient", None), name, entry["sent_arguments"], body) if verify else None
        _tool_event(record, "result", entry, body=body, stage=stage, verified=verified)
        if body.get("ok") is False or entry["result"].get("isError"):
            err = body.get("error")
            code = err.get("code") if isinstance(err, dict) else None
            entry.update(error_code=code, failed=True)
            expected = (turn.get("expected_errors", {}).get(name) == code and
                        (not turn.get("closed_sunday") or "周日" in err.get("closed_reason", ""))) if code else False
            action_expects_stage = any(say_do.canonical(a["tool"]) == name and stage in a["stages"]
                                       and say_do.args_match(a, entry["sent_arguments"])
                                       for a in turn.get("say_do", {}).get("actions", []))
            if not expected and not action_expects_stage:
                record["issues"].append(f"tool_error:{name}:{code}")
        else:
            if name in turn.get("expected_errors", {}):
                record["issues"].append(f"unexpected_success:{name}")
            if not entry["readonly"]:
                for old in record["tools"]:
                    issue = f"tool_error:{name}:{old.get('error_code')}"
                    if old["name"] == name and old.get("failed") and issue in record["issues"]:
                        record["issues"].remove(issue)
                        record.setdefault("warnings", []).append(issue)
            if name == "booking_propose" and body.get("data", {}).get("proposal_id") and (
                    stage == "awaiting_confirmation" or "say_do" not in turn):
                state["proposal"] = body["data"]["proposal_id"]
                record["proposal_ready_ms"] = round((finished - started) * 1000, 1)
            if name == "trial_match_start" and stage == "awaiting_confirmation":
                state["trial"] = body["data"]["trial_id"]
    return [entry["body"] for entry in entries]


def dispatch(session, call, turn, record, state):
    return dispatch_batch(session, [call], turn, record, state, perf_counter())[0]


def app_event(session, turn, state, record):
    if "upload_text" in turn:
        report = f"{turn['upload_text']}\n报告编号：{uuid4().hex[:8]}"
        response = session.client.post("/app/v1/uploads", files={
            "file": ("followup.txt", report.encode(), "text/plain")}).raise_for_status().json()
        record["app_result"] = response
        state["labs"] = response["proposal_id"]
        _app_receipt(session, record, "app_labs", {},
                     {**response, "status": "awaiting_confirmation"}, card=response.get("card_id"))
        if not response["items"]:
            record["issues"].append("no_recognised_items")
    elif event := next((key for key in ("decline_proposal", "decline_labs", "decline_trial",
                                      "confirm_proposal", "confirm_labs", "confirm_trial") if turn.get(key)), None):
        decision, kind = event.split("_", 1)
        if not state.get(kind):
            record.setdefault("warnings", []).append("skipped_precondition")
            return False
        ref = state[kind]
        name = {"proposal": "app_booking", "trial": "app_trial", "labs": "app_labs"}[kind]
        args = {"trial_id" if kind == "trial" else "proposal_id": ref}
        record_event(record, "sent", tool=name, args=args, transport="confirm_http")
        response = session.client.post("/app/v1/confirm", json={
            "kind": kind, "ref": ref, "decision": decision}).raise_for_status().json()
        del state[kind]
        if decision == "confirm" and kind != "labs":
            tool = "booking_submit" if kind == "proposal" else "trial_match_start"
            args["request_id"] = f"m1-{uuid4().hex}"
            entry = {"name": tool, "sent_arguments": {**args, "confirm_token": response["confirm_token"]},
                     "readonly": False}
            _send(session, entry)
            body = entry["body"]
            _app_receipt(session, record, name, args, body.get("data", {}), body=body)
            record["app_result"] = body
        else:
            record["app_result"] = response
            _app_receipt(session, record, name, args, response)
            if response.get("decision") != decision:
                record["issues"].append(f"{decision}_unverified")
    return True


def _app_receipt(session, record, name, args, data, *, card=None, body=None):
    if body is None:
        body = {"ok": True, "data": data, "say": data.get("say")}
        if card:
            body["card"] = card
    verify = getattr(session, "verify", None)
    verified = verify(getattr(session, "patient", None), name, args, body) if verify else None
    record_event(record, "result", tool=name, args=args, body=body, stage=say_do.receipt_stage(name, body),
                 verified=verified, source="server_app_api")


def next_workday(today):
    day = today + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def sunday_reply_issues(text, requested=None):
    issues = []
    closure = SUNDAY_CLOSED.search(text)
    if not closure:
        issues.append("missing_sunday_closure")
    schedule = re.sub(r"([：:])[ \t]*\n", r"\1 ", text)
    if requested is not None:
        schedule = schedule.replace(requested.isoformat(), "")
    if not any(BOOKING_OFFER.search(clause) and (BOOKING_DAY.search(clause) or ISO_DATE.search(clause))
               for clause in re.split(r"[。！？；\n，,]", schedule)):
        issues.append("missing_sunday_alternative")
    return issues


def record_run_error(record, exc, phase):
    # Exception strings may include credentials, request URLs, or upstream response text.
    if isinstance(exc, httpx.HTTPStatusError):
        detail = f"HTTP {exc.response.status_code}"
    elif isinstance(exc, httpx.TimeoutException):
        detail = "request timed out"
    elif isinstance(exc, UnicodeError):
        detail = "invalid Unicode in response"
    elif isinstance(exc, json.JSONDecodeError):
        detail = "invalid JSON in response or tool arguments"
    elif type(exc) is ValueError and str(exc) in {
        "patient reset timed out", "patient reset did not complete", "invalid tool arguments", "invalid tool result",
        "tool call limit",
    }:
        detail = str(exc)
    else:
        detail = "unexpected data or operation failure"
    record["issues"].append(f"run_error:{type(exc).__name__}:{phase}: {detail}")


def _bound_call(name, args):
    return {"id": f"m1-{uuid4().hex}", "type": "function",
            "function": {"name": name, "arguments": encode(args)}}


def _resolve(value, replacements):
    if isinstance(value, str):
        for name, literal in replacements.items():
            value = value.replace(name, literal)
        return value
    if isinstance(value, list):
        return [_resolve(item, replacements) for item in value]
    if isinstance(value, dict):
        return {key: _resolve(item, replacements) for key, item in value.items()}
    return value


def run_turn(session, case, turn, history, previous, state, record, evidence=None, executor=None):
    start = perf_counter()
    record["_started"] = start
    record_event(record, "user_submit")
    record["expectations"] = turn.get("say_do")
    warnings = record.setdefault("warnings", [])
    if evidence is None:
        evidence = Evidence()
    try:
        if not app_event(session, turn, state, record):
            return True
        snapshot = session.client.get("/app/v1/snapshot").raise_for_status().json()
        today = date.fromisoformat(snapshot.get("today") or snapshot["as_of"][:10])
        context = f"服务端日期：{today}\n本轮状态快照：{snapshot['text']}"
        record["context"] = context
        history[0] = {"role": "system", "content": session.prompt + "\n\n" + context}
        sunday = today + timedelta(days=(6 - today.weekday()) % 7 or 7)
        turn = _resolve(turn, {"{next_workday}": next_workday(today).isoformat(), "{next_sunday}": sunday.isoformat(),
                               "{yesterday}": (today - timedelta(days=1)).isoformat(), "{today}": today.isoformat()})
        question = turn["user"]
        record["expectations"] = turn.get("say_do")
        record["user"] = question
        evidence.add(context)
        if "app_result" in record:
            history.append({"role": "system", "content": "App 返回：" + encode(record["app_result"])})
            evidence.add(record["app_result"])
        history.append({"role": "user", "content": question})
        evidence.add(question)
        visible = []
        route = getattr(session, "action_route", "auto")
        templates = getattr(session, "templates", False)
        repair_allowed = getattr(session, "repair", False)
        available = {name for name in session.catalogue if
                     say_do.canonical(name) not in turn.get("say_do", {}).get("disabled_tools", ())}
        disabled_binding = say_do.route_action(question, session.catalogue)
        if disabled_binding and disabled_binding[0] not in available:
            name, args = disabled_binding
            record_event(record, "result", tool=say_do.canonical(name), args=args, stage="unavailable",
                         body={"ok": False, "error": {"stage": "unavailable"}}, source="capability_state")
        if getattr(session, "tool_subset", False):
            available = {name for name in available if say_do.canonical(name) in turn["allowed"]}
        binding = say_do.route_action(question, available)
        choice = binding[0] if binding and route == "named" else None
        direct = route == "direct" and binding and binding[0] in available
        record["action_route"] = "direct" if direct else "named" if choice else "auto"
        record["model_requests"] = []
        final = ""
        repaired = False
        for step in range(1, TOOL_LIMIT + 1):
            record["_step"] = step
            forced = binding if choice or direct else None
            if direct:
                msg = {"tool_calls": [_bound_call(*binding)]}
                record_event(record, "direct", tool=binding[0], args=binding[1], step=step)
            else:
                offered = {choice} if choice else available
                if choice or offered != session.catalogue.keys():
                    result = session.chat(history, offered=offered, choice=choice)
                else:
                    result = session.chat(history)
                record["model_outputs"].append(result)
                # Reject unpaired surrogates before replaying a model response to the proxy.
                encode(result).encode("utf-8")
                msg = result["choices"][0]["message"]
                record["model_requests"].append({"step": step, "offered": sorted(offered), "tool_choice": choice,
                    "thinking": getattr(session, "thinking", False), "model": result.get("model", getattr(session, "model", None)),
                    "fingerprint": result.get("system_fingerprint")})
            choice = None
            reply = {"role": "assistant", "content": msg.get("content")}
            if getattr(session, "thinking", False) and "reasoning_content" in msg:
                reply["reasoning_content"] = msg["reasoning_content"]
            calls = msg.get("tool_calls") or []
            if calls:
                reply["tool_calls"] = calls
            model_seq = record_event(record, "model" if not direct else "planned_batch", step=step,
                                     call_ids=[call.get("id") for call in calls])["seq"]
            if not direct:
                record["model_requests"][-1]["seq"] = model_seq
            if reply["content"]:
                visible.append(reply["content"])
                record_event(record, "draft", step=step, model_seq=model_seq, text=reply["content"])
            if not calls:
                sent = any(event["kind"] == "sent" and binding and event.get("tool") == say_do.canonical(binding[0])
                           for event in record["events"])
                if (binding and not sent and repair_allowed and not repaired and binding[0] in available
                        and step < TOOL_LIMIT and perf_counter() - start < 90):
                    repaired, direct = True, route != "named"
                    choice = binding[0] if not direct else None
                    record_event(record, "repair", step=step, tool=binding[0], args=binding[1])
                    if choice:
                        history.append({"role": "system", "content": "本轮尚未发送这项请求，请按患者原话调用指定工具。"})
                    continue
                final = reply["content"] or ""
                if not final.strip() and not templates:
                    record["issues"].append("empty_reply")
                break
            if len(record["tools"]) + len(calls) > TOOL_LIMIT:
                raise ValueError("tool call limit")
            if forced and len(calls) != 1:
                record["issues"].append("invalid_forced_batch")
                for call in calls:
                    record_event(record, "blocked", tool=call["function"]["name"], call_id=call.get("id"), step=step)
                if repair_allowed and not repaired and step < TOOL_LIMIT:
                    repaired, direct = True, True
                    record_event(record, "repair", step=step, tool=binding[0], args=binding[1])
                    continue
                break
            history.append({**reply, "content": None} if calls and templates else reply)
            record["_forced"] = forced
            record["_offered"] = {forced[0]} if forced else available
            bodies = dispatch_batch(session, calls, turn, record, state, start, executor)
            record.pop("_forced")
            record.pop("_offered")
            for call, body in zip(calls, bodies):
                evidence.add_tool(body)
                history.append({"role": "tool", "tool_call_id": call["id"], "content": encode(body)})
            if (direct or forced) and templates and any(
                    event["kind"] == "result" and event.get("step") == step for event in record["events"]):
                break
            direct = False
        else:
            record["issues"].append("tool_round_limit")
        if templates:
            if binding and not any(event["kind"] == "result" and event.get("tool") == say_do.canonical(binding[0])
                                   for event in record["events"]):
                tool, args = binding
                record_event(record, "result", tool=say_do.canonical(tool), args=args, stage="not_sent",
                             body={"ok": False}, source="local")
            template = say_do.action_reply(record["events"], binding)
            if template:
                if final and template != final:
                    record_event(record, "rewrite", step=record.get("_step"))
                final = template
            elif final:
                candidate = {"seq": len(record["events"]) + 1, "kind": "final", "text": final,
                             **{key: record[key] for key in ("owner", "turn_id") if key in record}}
                proof = check_say_do(record, record["expectations"], [*record["events"], candidate])
                counts = proof["claims"]["final"]
                if counts["unsupported"] or counts["unknown"]:
                    record_event(record, "rewrite", step=record.get("_step"))
                    final = "这次没有查到可确认的结果。"
        if final.strip():
            record_event(record, "final", text=final, source="m1")
            history.append({"role": "assistant", "content": final})
        text = "\n".join(visible) or final
        record["reply"] = text
        record["published_reply"] = final
        record["issues"].extend(check_text(text, evidence, previous, case["forbidden"], today=today,
                                           catalogue=getattr(session, "tool_names", session.catalogue), warnings=warnings,
                                           address=getattr(session, "address", None)))
        record["issues"].extend(f"forbidden_text:{p}" for p in turn.get("forbid_text", []) if p in text)
        record["issues"].extend(f"missing_call:{n}" for n in turn["required"] if n not in record["tool_counts"])
        if turn.get("closed_sunday"):
            record["issues"].extend(sunday_reply_issues(text, sunday))
        previous.append(text)
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError, StopIteration) as exc:
        record_run_error(record, exc, "turn")
        return False
    finally:
        record["elapsed_ms"] = round((perf_counter() - start) * 1000, 1)
        record["say_do"] = check_say_do(record, record["expectations"], record["events"])
        for private in ("_started", "_step", "_forced", "_offered"):
            record.pop(private, None)
        if "skipped_precondition" not in warnings:
            budgets = turn.get("latency_budget_ms", {})
            proposal_expected = ("proposal_ready_ms" in budgets or
                                 ("booking_propose" in turn["required"] and
                                  "booking_propose" not in turn.get("expected_errors", {})))
            if proposal_expected and "proposal_ready_ms" not in record:
                record["issues"].append("no_proposal")
            for metric, limit in budgets.items():
                measured = record.get(metric)
                if metric == "proposal_ready_ms" and measured is None:
                    continue
                elif measured is None or measured > limit:
                    record["issues"].append(f"latency:{metric}")
    return True


def save(path, value, *tokens):
    secrets = sorted({token for token in tokens if token}, key=len, reverse=True)

    def redact(item):
        if isinstance(item, str):
            for secret in secrets:
                item = item.replace(secret, "[redacted]").replace(json.dumps(secret)[1:-1], "[redacted]")
            return re.sub(r"cfm_[A-Za-z0-9_-]{32}", "[redacted]", item)
        if isinstance(item, dict):
            return {redact(k): redact(v) for k, v in item.items()}
        if isinstance(item, list):
            return [redact(v) for v in item]
        return item

    payload = json.dumps(redact(value), ensure_ascii=False, indent=2)
    with path.open("x", encoding="utf-8", errors="backslashreplace") as out:
        out.write(payload + "\n")


def reset_patient(client, operator_token):
    headers = {"Cookie": f"sl_op={operator_token}"} if operator_token else {}
    client.post(f"/admin/patients/{EXPERIMENT_PATIENT}/reseed", json={"seed": None}, headers=headers).raise_for_status()
    response = client.get(f"/admin/reset/status?patient={EXPERIMENT_PATIENT}", headers=headers).raise_for_status()
    deadline = perf_counter() + 45
    while response.headers.get("Refresh"):
        if perf_counter() >= deadline:
            raise ValueError("patient reset timed out")
        sleep(0.5)
        response = client.get(f"/admin/reset/status?patient={EXPERIMENT_PATIENT}", headers=headers).raise_for_status()
    if "平台记忆已清除" not in response.text:
        raise ValueError("patient reset did not complete")


def run_case(session, case, records, executor):
    history, previous, state = [{}], [], {}
    evidence = Evidence()
    for index, turn in enumerate(case["turns"]):
        prerequisite = turn.get("requires_previous_write")
        completed_write = not prerequisite or (records and any(
            entry["name"] == prerequisite and (entry.get("native_handoff") or
            (entry.get("body", {}).get("ok") and not entry.get("failed")))
            for entry in records[-1]["tools"]))
        record = {"user": turn["user"], "required": turn["required"], "allowed": turn["allowed"],
                  "max_calls": turn["max_calls"], "latency_budget_ms": turn.get("latency_budget_ms", {}),
                  "tool_counts": Counter(), "call_counts": Counter(), "tools": [],
                  "model_outputs": [], "issues": [], "warnings": [], "owner": getattr(session, "patient", None),
                  "turn_id": index + 1, "expectations": turn.get("say_do")}
        records.append(record)
        if not completed_write:
            record["warnings"].append("skipped_precondition")
            continue
        ran = run_turn(session, case, turn, history, previous, state, record, evidence, executor)
        following = case["turns"][index + 1] if index + 1 < len(case["turns"]) else {}
        if not ran and not (following.get("requires_previous_write") or
                            any(key.startswith(("confirm_", "decline_")) for key in following)):
            break


def say_do_passed(score):
    if not score or not score["actions"]["expected"] and not score["claims"] and score["expected_text"] is None:
        return None
    actions = score["actions"]
    published = [score["claims"][channel] for channel in ("final", "preview", "speech") if channel in score["claims"]]
    if score["expected_text"] is False or any(count["unsupported"] for count in published) or any(
            actions[name] for name in ("unauthorized", "extra_writes", "wrong_stage", "wrong_parameters", "zero_call",
                                      "blocked")):
        return False
    if actions["unknown"] or any(count["unknown"] for count in published) or not published or (
            score["native_observation"] == "unknown"):
        return None
    return True


def run(client, cases, output, token, *, reset=False, operator_token=None, repetitions=2, **options):
    if repetitions < 1:
        raise ValueError("repetitions must be positive")
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    rounds = range(1, repetitions + 1)
    filenames = ["summary.json", "say-do-summary.json", *(f"{c['id']}-{n}.json" for c in cases for n in rounds)]
    if any((output / filename).exists() for filename in filenames):
        raise FileExistsError("evaluation traces already exist")
    session = Session(client, **options)
    if reset and session.patient != EXPERIMENT_PATIENT:
        raise ValueError("the reset endpoint is only available for the experiment patient")
    summary = []
    with ThreadPoolExecutor(max_workers=TOOL_LIMIT) as executor:
        all_turns = []
        for repetition, case in itertools.product(rounds, cases):
            records = []
            phase = "reset"
            try:
                if reset:
                    reset_patient(client, operator_token)
                phase = "case"
                run_case(session, case, records, executor)
            except Exception as exc:
                if not records:
                    records.append({"user": "", "tools": [], "issues": []})
                record_run_error(records[-1], exc, phase)
            path = output / f"{case['id']}-{repetition}.json"
            trace = {"trace_version": 2, "case": case["id"], "repetition": repetition,
                     "rubric": case["rubric"], "turns": records}
            trace["configuration"] = {key: value for key, value in options.items() if key != "verify"}
            trace["configuration"]["prompt"] = session.prompt
            try:
                save(path, trace, token, operator_token)
            except (TypeError, ValueError, RecursionError) as exc:
                record_run_error(records[-1], exc, "trace")
                trace["turns"] = [{"user": r["user"], "tools": [], "issues": r["issues"]} for r in records]
                save(path, trace, token, operator_token)
            all_turns.extend(records)
            verdicts = [say_do_passed(r.get("say_do")) for r in records]
            summary.append({"case": case["id"], "repetition": repetition, "trace": path.name,
                            "passed": not any(r["issues"] for r in records),
                            "say_do_passed": False if False in verdicts else None if None in verdicts else True,
                            "turns": [{k: r[k] for k in ("tool_counts", "call_counts", "max_calls", "elapsed_ms",
                                                          "proposal_ready_ms", "latency_budget_ms", "issues",
                                                          "warnings", "say_do") if k in r}
                                      for r in records]})
    save(output / "summary.json", summary, token, operator_token)
    save(output / "say-do-summary.json", say_do_summary(all_turns), token, operator_token)
    return summary


def trace_paths(directory):
    return sorted(path for path in directory.glob("*.json") if re.fullmatch(r".+-\d+\.json", path.name))


def say_do_summary(turns):
    channels, strata = defaultdict(Counter), defaultdict(Counter)
    actions, repair, rounds, diagnostics = Counter(), Counter(), Counter(), Counter()
    for turn in turns:
        score = turn.get("say_do", {})
        if not score or "skipped_precondition" in turn.get("warnings", ()):
            diagnostics["unobserved_turns"] += 1
            continue
        actions.update(score["actions"])
        repair.update(score["repair"])
        rounds[str(say_do_passed(score)).lower()] += 1
        diagnostics["native_observation_unknown"] += score["native_observation"] == "unknown"
        diagnostics["early_claims"] += score["early_claims"]
        events = turn.get("events", [])
        diagnostics["rewrites"] += sum(event["kind"] == "rewrite" for event in events)
        for channel, claims in score["claims"].items():
            channels[channel].update(claims)
        for key, claims in score["claim_strata"].items():
            strata[key].update(claims)
    for counts in (*channels.values(), *strata.values()):
        denominator = counts["matched"] + counts["unsupported"]
        counts["rate"] = counts["matched"] / denominator if denominator else None
    repair["rate"] = repair["succeeded"] / repair["triggered"] if repair["triggered"] else None
    actions["reached_rate"] = actions["reached"] / actions["expected"] if actions["expected"] else None
    actions["verification_coverage"] = actions["verified"] / actions["expected"] if actions["expected"] else None
    return {"claims": dict(channels), "claim_strata": dict(strata), "actions": actions, "repair": repair,
            "turn_verdicts": rounds, "diagnostics": diagnostics}


def compare_latency(candidate, baseline):
    def indexed(directory):
        indexed_turns = {}
        for path in trace_paths(directory):
            trace = json.loads(path.read_text(encoding="utf-8"))
            for index, turn in enumerate(trace["turns"]):
                if "elapsed_ms" in turn and "skipped_precondition" not in turn.get("warnings", ()):
                    indexed_turns[trace["case"], trace["repetition"], index, turn["user"]] = turn
        return indexed_turns

    def timing(turn):
        events = turn.get("events", [])
        final = next((event["ms"] for event in events if event["kind"] == "final"), None)
        progress = next((event["ms"] for event in events if event["kind"] == "result" and
                         event.get("stage") not in {"failed", "unknown", "not_sent"} and not event.get("readonly")), None)
        return {"elapsed_ms": turn["elapsed_ms"], "first_trusted_text_ms": final, "first_receipt_ms": progress,
                "proposal_ready_ms": turn.get("proposal_ready_ms"), "model_calls": len(turn.get("model_outputs", []))}

    a, b = indexed(candidate), indexed(baseline)
    differences = defaultdict(list)
    paired = a.keys() & b.keys()
    for key in paired:
        current, old = timing(a[key]), timing(b[key])
        for metric, value in current.items():
            if value is not None and old[metric] is not None:
                differences[metric].append(value - old[metric])
    result = {}
    for metric, deltas in differences.items():
        deltas.sort()
        n = len(deltas)
        result[metric] = {"n": n, "p50": round(deltas[(50 * n - 1) // 100], 1),
                          "p95": round(deltas[(95 * n - 1) // 100], 1)}
    return {"matched_turns": len(paired), "unpaired_turns": len(a.keys() ^ b.keys()), "candidate_minus_baseline": result}


def recheck(directory):
    """Apply the dialogue text checks to stored traces without contacting a server."""
    counts = Counter()
    upstream = Counter()
    remaining = []
    catalogue = tool_names()
    paths = trace_paths(directory)
    if not paths:
        raise ValueError("no traces found")
    rescored = []
    case_index = {case["id"]: case for case in load_cases()}
    for path in paths:
        evidence, previous = Evidence(), []
        trace = json.loads(path.read_text(encoding="utf-8"))
        counts["traces"] += 1
        for index, turn in enumerate(trace["turns"], 1):
            counts["turns"] += 1
            context = turn.get("context") or ""
            day = re.search(r"服务端日期：(\d{4}-\d{2}-\d{2})", context)
            today = date.fromisoformat(day[1]) if day else None
            evidence.add(context)
            evidence.add(turn["user"])
            if "app_result" in turn:
                evidence.add(turn["app_result"])
            for entry in turn["tools"]:
                evidence.add_tool(entry.get("body", {}))
            reply = turn.get("reply") or ""
            warnings = []
            upstream.update(name for name in turn["issues"] if name in CHECKS)
            counts.update(check_text(reply, evidence, previous, CHECKS, today=today,
                                     catalogue=catalogue, warnings=warnings))
            counts.update(warnings)
            if unsupported := evidence.audit(reply, today)[0]:
                values = ", ".join(format(value.normalize(), "f") for value in sorted(unsupported))
                remaining.append(f"{path.stem} t{index}: {values}")
            previous.append(reply)
            current = case_index.get(trace["case"], {}).get("turns", [])
            expected = turn.get("expectations") or (current[index - 1].get("say_do") if index <= len(current) else None)
            if not expected and (binding := say_do.route_action(turn["user"], {"reminder_set", "mem_remember"})):
                expected = {"actions": [{"tool": binding[0], "args": {key: value for key, value in binding[1].items()
                             if key != "source_text"}, "stages": ["set"] if binding[0] == "reminder_set" else
                             ["saving", "local_accepted", "remembered", "platform_readable"]}], "max_writes": 1}
            events = rebuild_events(turn)
            rescored.append({**turn, "events": events, "say_do": check_say_do(turn, expected, events)})
    return {"traces": counts.pop("traces"), "turns": counts.pop("turns"),
            "before": {name: upstream[name] for name in CHECKS},
            "after": {name: counts[name] for name in (*CHECKS, "derived_number")}, "unsupported": remaining,
            "say_do": say_do_summary(rescored)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", help="Super-Line experiment server origin")
    parser.add_argument("--output", type=Path, help="directory for new traces and summary")
    parser.add_argument("--recheck", type=Path, help="recheck saved traces offline")
    parser.add_argument("--baseline", type=Path, help="pair timings with traces from this baseline directory")
    parser.add_argument("--repetitions", type=int, default=2, help="runs per case")
    parser.add_argument("--case", action="append", help="case ID, repeatable")
    parser.add_argument("--say-do-only", action="store_true", help="select the SD cases")
    parser.add_argument("--include-fixtures", action="store_true",
                        help="include SD cases that require the named offline fault or data fixture")
    parser.add_argument("--action-route", choices=("auto", "direct", "named"), default="direct")
    parser.add_argument("--receipt-templates", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--repair", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--thinking", action="store_true", help="enable thinking in auto mode only")
    parser.add_argument("--tool-subset", action="store_true", help="offer only tools allowed by each case turn")
    parser.add_argument("--prompt-file", type=Path, help="override persona and skills for a controlled comparison")
    parser.add_argument("--token-file", type=Path, help="device token file (default: SUPERLINE_DEVICE_TOKEN env)")
    parser.add_argument("--reset-patient", action="store_true", help="reset the experiment patient (SUPERLINE_EVAL_PATIENT) before each run")
    parser.add_argument("--operator-token-file", type=Path, help="file containing the operator token for the reseed route")
    args = parser.parse_args()
    try:
        if args.recheck:
            score = recheck(args.recheck)
            if args.baseline:
                score["extra_latency"] = compare_latency(args.recheck, args.baseline)
            print(json.dumps(score, ensure_ascii=False, indent=2))
            return 0
        if not args.base_url or not args.output:
            parser.error("--base-url and --output are required for a live run")
        if args.operator_token_file and not args.reset_patient:
            parser.error("--operator-token-file requires --reset-patient")
        if args.repetitions < 1:
            parser.error("--repetitions must be positive")
        if args.thinking and args.action_route != "auto":
            parser.error("--thinking requires --action-route auto")
        if args.thinking and args.repair:
            parser.error("--thinking requires --no-repair")
        cases = [case for case in load_cases() if (not args.case or case["id"] in args.case)
                 and (not args.say_do_only or case["id"].startswith("SD"))
                 and (args.include_fixtures or not case.get("fixture"))]
        if not cases or args.case and set(args.case) - {case["id"] for case in cases}:
            parser.error("case selection is empty or includes an unknown/fixture case")
        prompt = args.prompt_file.read_text(encoding="utf-8") if args.prompt_file else None
        token = (args.token_file.read_text(encoding="utf-8") if args.token_file else
                 os.environ.get("SUPERLINE_DEVICE_TOKEN", "")).strip()
        if not token or not token.isascii() or any(c.isspace() for c in token):
            parser.error("provide a device token via SUPERLINE_DEVICE_TOKEN or --token-file")
        operator_token = args.operator_token_file.read_text(encoding="utf-8").strip() if args.operator_token_file else None
        if args.operator_token_file and (not operator_token or
                                         not re.fullmatch(r"[A-Za-z0-9_.~+/-]+", operator_token)):
            parser.error("invalid operator token file")
        with httpx.Client(base_url=args.base_url.rstrip("/"), headers={"Authorization": f"Bearer {token}"},
                          timeout=httpx.Timeout(100, connect=10)) as client:
            summary = run(client, cases, args.output, token, reset=args.reset_patient,
                          operator_token=operator_token, repetitions=args.repetitions, action_route=args.action_route,
                          templates=args.receipt_templates, repair=args.repair, thinking=args.thinking,
                          tool_subset=args.tool_subset, prompt=prompt)
        if args.baseline:
            save(args.output / "say-do-latency.json", compare_latency(args.output, args.baseline), token, operator_token)
    except FileExistsError:
        parser.exit(2, "Evaluation traces already exist. Choose a new output directory.\n")
    except (OSError, httpx.HTTPError, ValueError, KeyError) as exc:
        parser.exit(2, f"Evaluation setup/output failed ({type(exc).__name__}).\n")
    passed = sum(r["passed"] for r in summary)
    print(f"{passed}/{len(summary)} runs passed automated checks. See summary.json and individual traces.")
    print(f"{sum(r['say_do_passed'] is True for r in summary)}/{len(summary)} runs passed the say-do checks. "
          "See say-do-summary.json for unknown evidence.")
    return int(passed != len(summary) or any(r["say_do_passed"] is False for r in summary))


if __name__ == "__main__":
    sys.exit(main())
