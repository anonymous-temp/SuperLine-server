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

ROOT = Path(__file__).resolve().parents[1]
CHECKS = ("card_marker", "repeated_address", "third_person", "unsupported_number", "repeated_disclaimer",
          "too_long", "tool_name_leak", "internal_word")
CARD = re.compile(r"superline[-_ ]card|\bcard_[A-Za-z0-9_-]+|\[\[?card[:\s]|<card\b", re.I)
ADDRESS = "周叔"
THIRD = re.compile(r"(?:这位|该|这名)患者|(?:患者|周叔)(?:今天|目前|最近|表示|的病情)|"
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
EXPERIMENT_PATIENT = "P000043"
SUNDAY_CLOSED = re.compile(r"(?:周[日天]|星期[日天]|礼拜[日天])[^。！？\n，,]{0,24}"
                           r"(?:不开放|不安排|不提供|不出诊|不接诊|不上班|不能约|不办理|不做|暂停|休息|关闭|没有|无)")
BOOKING_DAY = re.compile(r"(?:周|星期|礼拜)[一二三四五六]|(?:\d{1,2}\s*月\s*)?\d{1,2}\s*[日号]")
BOOKING_OFFER = re.compile(r"(?<!不)(?<!没)(?:可以|可约|可选|能约|开放|有号|有空|有时段|可安排|改到|改约|候选)")


def load_cases():
    return json.loads((ROOT / "superline/medical/eval/cases.json").read_text(encoding="utf-8"))


def tool_names():
    tools = json.loads((ROOT / "contracts/tools.json").read_text(encoding="utf-8"))["tools"]
    return {tool["name"] for tool in tools} | {"patient_snapshot", "health_overview", NATIVE["name"]}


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


def check_text(text, evidence, previous, forbidden, *, today=None, catalogue=(), warnings=None):
    if isinstance(evidence, str):
        captured = Evidence()
        captured.add(evidence)
        evidence = captured
    unsupported, derived = evidence.audit(text, today)
    if derived and warnings is not None:
        warnings.append("derived_number")
    greetings = text.count(ADDRESS)
    disclaimers = DISCLAIMER.findall(text)
    matches = {
        "card_marker": CARD.search(text), "third_person": THIRD.search(text),
        "repeated_address": greetings >= 2 or (greetings and any(ADDRESS in old for old in previous)),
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
    def __init__(self, client):
        self.client = client
        self.ids = itertools.count(1)
        bootstrap = client.get("/app/v1/bootstrap").raise_for_status().json()
        self.model = bootstrap["model"]["main"]
        self.patient = bootstrap.get("patient", {}).get("id")
        layer = bootstrap["medical_layer"]
        if not layer["enabled"]:
            raise ValueError("medical layer disabled")
        self.prompt = "\n\n".join([layer["persona"], *(s["content"] for s in layer["skills"])])
        init = self.rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                       "clientInfo": {"name": "m1-eval", "version": "1"}})
        client.headers["MCP-Protocol-Version"] = init["protocolVersion"]
        client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}).raise_for_status()
        medical = {name for group in layer["tool_groups"].values() for name in group}
        tools = self.rpc("tools/list", {})["tools"]
        self.tool_names = {tool["name"] for tool in tools} | {NATIVE["name"]}
        self.catalogue = {t["name"]: t for t in tools if t["name"] in medical}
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

    def chat(self, messages):
        return self.client.post("/v1/chat/completions", json={
            "model": self.model, "messages": messages, "tools": self.schemas,
            "thinking": {"type": "disabled"}, "stream": False,
        }).raise_for_status().json()


def tool_body(result):
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    body = json.loads(next(c["text"] for c in result["content"] if c.get("type") == "text"))
    if not isinstance(body, dict):
        raise ValueError("invalid tool result")
    return body


def _write_parameters(args):
    return {key: value for key, value in args.items() if key not in ("request_id", "reason")}


def _plan_call(session, call, turn, record):
    name = call["function"]["name"]
    record["tool_counts"][name] += 1
    args = json.loads(call["function"]["arguments"])
    if not isinstance(args, dict):
        raise ValueError("invalid tool arguments")
    spec = session.catalogue.get(name)
    readonly = spec is not None and spec.get("annotations", {}).get("readOnlyHint") is True
    entry = {"name": name, "arguments": call["function"]["arguments"], "readonly": readonly}
    prior = [e for e in record["tools"] if e["name"] == name and
             ("sent_arguments" in e or e.get("native_handoff"))]
    tolerated = turn.get("tolerated", ())
    record["tools"].append(entry)
    counts = record.setdefault("call_counts", Counter())
    counts["reads" if readonly else "writes"] += 1
    if readonly and name in tolerated:
        record.setdefault("warnings", []).append(f"extra_read:{name}")
    elif readonly:
        reads = sum(e["readonly"] and e["name"] not in tolerated for e in record["tools"])
        if name not in turn["allowed"] or reads > turn["max_calls"]:
            record["issues"].append(f"unexpected_call:{name}")
    unsafe_write = not readonly and (
        name not in turn["allowed"] or len(prior) >= 2 or
        (prior and (not prior[0].get("failed") or
                    _write_parameters(args) == _write_parameters(prior[0]["sent_arguments"])))
    )
    if (spec is None or unsafe_write or "confirm_token" in args or name == "booking_submit"
            or (name == "doc_recognize" and args.get("commit"))):
        record["issues"].append(f"blocked_call:{name}")
        entry["body"] = {"ok": False, "error": "此轮请求未授权执行这项操作。"}
    elif name == "delegate_task":
        entry["native_handoff"] = True
        entry["body"] = {"status": "handed_off", "message": "已交给手机执行，结果出来后会回报；目前还没有结果。"}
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
    finally:
        entry["elapsed_ms"] = round((perf_counter() - started) * 1000, 1)
    return perf_counter()


def dispatch_batch(session, calls, turn, record, state, started, executor=None):
    # Reserve write permissions before launching any call in this model message.
    entries = [_plan_call(session, call, turn, record) for call in calls]
    pending = [entry for entry in entries if "sent_arguments" in entry]
    if executor and len(pending) > 1:
        futures = [executor.submit(_send, session, entry) for entry in pending]
        # Finish sibling calls before a failed case can reset the patient for the next repetition.
        wait(futures)
        completed = [future.result() for future in futures]
    else:
        completed = [_send(session, entry) for entry in pending]
    for entry, finished in zip(pending, completed):
        body, name = entry["body"], entry["name"]
        if body.get("ok") is False or entry["result"].get("isError"):
            err = body.get("error")
            code = err.get("code") if isinstance(err, dict) else None
            entry.update(error_code=code, failed=True)
            expected = (turn.get("expected_errors", {}).get(name) == code and
                        (not turn.get("closed_sunday") or "周日" in err.get("closed_reason", ""))) if code else False
            if not expected:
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
            if name == "booking_propose":
                state["proposal"] = body["data"]["proposal_id"]
                record["proposal_ready_ms"] = round((finished - started) * 1000, 1)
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
        if not response["items"]:
            record["issues"].append("no_recognised_items")
    elif turn.get("decline_proposal") or turn.get("decline_labs"):
        kind = "labs" if turn.get("decline_labs") else "proposal"
        if not state.get(kind):
            record.setdefault("warnings", []).append("skipped_precondition")
            return False
        response = session.client.post("/app/v1/confirm", json={
            "kind": kind, "ref": state[kind], "decision": "decline"}).raise_for_status().json()
        del state[kind]
        record["app_result"] = response
        if response.get("decision") != "decline":
            record["issues"].append("decline_unverified")
    return True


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


def run_turn(session, case, turn, history, previous, state, record, evidence=None, executor=None):
    start = perf_counter()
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
        question = turn["user"].replace("{next_workday}", next_workday(today).isoformat())
        sunday = today + timedelta(days=(6 - today.weekday()) % 7 or 7)
        question = question.replace("{next_sunday}", sunday.isoformat())
        record["user"] = question
        evidence.add(context)
        if "app_result" in record:
            history.append({"role": "system", "content": "App 返回：" + encode(record["app_result"])})
            evidence.add(record["app_result"])
        history.append({"role": "user", "content": question})
        evidence.add(question)
        visible = []
        for _ in range(TOOL_LIMIT):
            result = session.chat(history)
            record["model_outputs"].append(result)
            # Reject unpaired surrogates before replaying a model response to the proxy.
            encode(result).encode("utf-8")
            msg = result["choices"][0]["message"]
            reply = {"role": "assistant", "content": msg.get("content")}
            calls = msg.get("tool_calls") or []
            if calls:
                reply["tool_calls"] = calls
            history.append(reply)
            if reply["content"]:
                visible.append(reply["content"])
            if not calls:
                if not reply["content"] or not reply["content"].strip():
                    record["issues"].append("empty_reply")
                break
            if len(record["tools"]) + len(calls) > TOOL_LIMIT:
                raise ValueError("tool call limit")
            bodies = dispatch_batch(session, calls, turn, record, state, start, executor)
            for call, body in zip(calls, bodies):
                evidence.add_tool(body)
                history.append({"role": "tool", "tool_call_id": call["id"], "content": encode(body)})
        else:
            record["issues"].append("tool_round_limit")
        text = "\n".join(visible)
        record["reply"] = text
        record["issues"].extend(check_text(text, evidence, previous, case["forbidden"], today=today,
                                           catalogue=getattr(session, "tool_names", session.catalogue), warnings=warnings))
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
    response = client.post("/admin/reset", data={"patient": EXPERIMENT_PATIENT}, headers=headers).raise_for_status()
    deadline = perf_counter() + 45
    while response.headers.get("Refresh"):
        if perf_counter() >= deadline:
            raise ValueError("patient reset timed out")
        sleep(0.5)
        response = client.get("/admin/reset/status", headers=headers).raise_for_status()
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
                  "model_outputs": [], "issues": [], "warnings": []}
        records.append(record)
        if not completed_write:
            record["warnings"].append("skipped_precondition")
            continue
        ran = run_turn(session, case, turn, history, previous, state, record, evidence, executor)
        following = case["turns"][index + 1] if index + 1 < len(case["turns"]) else {}
        if not ran and not (following.get("requires_previous_write") or following.get("decline_labs") or
                            following.get("decline_proposal")):
            break


def run(client, cases, output, token, *, reset=False, operator_token=None):
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    filenames = ["summary.json", *(f"{c['id']}-{n}.json" for c in cases for n in (1, 2))]
    if any((output / filename).exists() for filename in filenames):
        raise FileExistsError("evaluation traces already exist")
    session = Session(client)
    if reset and session.patient != EXPERIMENT_PATIENT:
        raise ValueError("the reset endpoint is only available for the experiment patient")
    summary = []
    with ThreadPoolExecutor(max_workers=TOOL_LIMIT) as executor:
        for case, repetition in itertools.product(cases, (1, 2)):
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
            trace = {"case": case["id"], "repetition": repetition, "rubric": case["rubric"], "turns": records}
            try:
                save(path, trace, token, operator_token)
            except (TypeError, ValueError, RecursionError) as exc:
                record_run_error(records[-1], exc, "trace")
                trace["turns"] = [{"user": r["user"], "tools": [], "issues": r["issues"]} for r in records]
                save(path, trace, token, operator_token)
            summary.append({"case": case["id"], "repetition": repetition, "trace": path.name,
                            "passed": not any(r["issues"] for r in records),
                            "turns": [{k: r[k] for k in ("tool_counts", "call_counts", "max_calls", "elapsed_ms",
                                                          "proposal_ready_ms", "latency_budget_ms", "issues",
                                                          "warnings") if k in r}
                                      for r in records]})
    save(output / "summary.json", summary, token, operator_token)
    return summary


def recheck(directory):
    """Apply the dialogue text checks to stored traces without contacting a server."""
    counts = Counter()
    upstream = Counter()
    remaining = []
    catalogue = tool_names()
    paths = sorted(directory.glob("*-[12].json"))
    if not paths:
        raise ValueError("no traces found")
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
    return {"traces": counts.pop("traces"), "turns": counts.pop("turns"),
            "before": {name: upstream[name] for name in CHECKS},
            "after": {name: counts[name] for name in (*CHECKS, "derived_number")}, "unsupported": remaining}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", help="Super-Line experiment server origin")
    parser.add_argument("--output", type=Path, help="directory for new traces and summary")
    parser.add_argument("--recheck", type=Path, help="recheck saved traces offline")
    parser.add_argument("--token-file", type=Path, help="device token file (default: SUPERLINE_DEVICE_TOKEN env)")
    parser.add_argument("--reset-patient", action="store_true", help="reset P000043 before each experiment run")
    parser.add_argument("--operator-token-file", type=Path, help="file containing the token for /admin/reset")
    args = parser.parse_args()
    try:
        if args.recheck:
            print(json.dumps(recheck(args.recheck), ensure_ascii=False, indent=2))
            return 0
        if not args.base_url or not args.output:
            parser.error("--base-url and --output are required for a live run")
        if args.operator_token_file and not args.reset_patient:
            parser.error("--operator-token-file requires --reset-patient")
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
            summary = run(client, load_cases(), args.output, token, reset=args.reset_patient,
                          operator_token=operator_token)
    except FileExistsError:
        parser.exit(2, "Evaluation traces already exist. Choose a new output directory.\n")
    except (OSError, httpx.HTTPError, ValueError, KeyError) as exc:
        parser.exit(2, f"Evaluation setup/output failed ({type(exc).__name__}).\n")
    passed = sum(r["passed"] for r in summary)
    print(f"{passed}/{len(summary)} runs passed automated checks. See summary.json and individual traces.")
    return int(passed != len(summary))


if __name__ == "__main__":
    sys.exit(main())
