"""Run the multi-turn medical dialogue suite against an experiment server.

Usage: SUPERLINE_DEVICE_TOKEN=... python scripts/m1_eval.py --base-url URL --output DIR
Use an experiment patient: expected check-ins, memory writes and proposals use real MCP.
The phone-only delegate_task is observed at handoff. There is no Android executor here.
"""
import argparse
from collections import Counter
import itertools
import json
import os
from pathlib import Path
import re
import sys
from time import perf_counter
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]
CHECKS = ("card_marker", "repeated_address", "third_person", "unsupported_number", "repeated_disclaimer")
CARD = re.compile(r"superline[-_ ]card|\bcard_[A-Za-z0-9_-]+|\[\[?card[:\s]|<card\b", re.I)
ADDRESS = re.compile(r"(?:^|(?<=[。！？\n]))\s*周叔[，,：:]")
THIRD = re.compile(r"(?:这位|该|这名)患者|(?:患者|周叔)(?:今天|目前|最近|表示|的病情)|"
                   r"(?:建议|告诉|提醒)他(?:去|联系|就医)|他(?:今天用了|目前的病情|的(?:病程|化验|垫片|预约))")
DISCLAIMER = re.compile(r"请遵医嘱|仅供参考|不(?:能)?替代.{0,8}(?:诊断|诊疗|医生)|"
                        r"(?:不是|不构成)(?:医疗|治疗)建议|最终由研究医生判断")
NUMBER = re.compile(r"(?<![A-Za-z0-9_.])\d+(?:\.\d+)?")
CN_COUNT = re.compile(r"([零一二两三四五六七八九十]+)(?=\s*(?:片|组|毫克|毫升|克|次/日))")
CN_DIGITS = dict(zip("零一二三四五六七八九", range(10))) | {"两": 2}
NATIVE = {"name": "delegate_task", "description": "把用户明确交代的手机、上网或文件操作交给独立任务。",
          "inputSchema": {"type": "object", "required": ["title", "goal"],
                          "properties": {"title": {"type": "string"}, "goal": {"type": "string"}}}}
TOOL_LIMIT = 12


def load_cases():
    return json.loads((ROOT / "superline/medical/eval/cases.json").read_text(encoding="utf-8"))


def numbers(text):
    values = {v.lstrip("0") or "0" for v in NUMBER.findall(text)}
    for value in CN_COUNT.findall(text):
        if value in CN_DIGITS:
            values.add(str(CN_DIGITS[value]))
        elif value.count("十") == 1:
            tens, ones = value.split("十")
            if tens in ("", *CN_DIGITS) and ones in ("", *CN_DIGITS):
                values.add(str(10 * CN_DIGITS.get(tens, 1) + CN_DIGITS.get(ones, 0)))
    return values


def check_text(text, evidence, previous, forbidden):
    sentences = [s.strip() for s in re.split(r"[。！？\n]+", text) if s.strip()]
    greetings = len(ADDRESS.findall(text))
    repeated_address = greetings >= 2 or (greetings and previous and
                                           all(ADDRESS.match(s) for s in [*previous, *sentences]))
    disclaimers = DISCLAIMER.findall(text)
    matches = {
        "card_marker": CARD.search(text), "third_person": THIRD.search(text),
        "repeated_address": repeated_address,
        "unsupported_number": numbers(text) - numbers(evidence),
        "repeated_disclaimer": len(disclaimers) > 1 or
            any(phrase in old for phrase in disclaimers for old in previous),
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
        layer = bootstrap["medical_layer"]
        if not layer["enabled"]:
            raise ValueError("medical layer disabled")
        self.prompt = "\n\n".join([layer["persona"], *(s["content"] for s in layer["skills"])])
        init = self.rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                       "clientInfo": {"name": "m1-eval", "version": "1"}})
        client.headers["MCP-Protocol-Version"] = init["protocolVersion"]
        client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}).raise_for_status()
        medical = {name for group in layer["tool_groups"].values() for name in group}
        self.catalogue = {t["name"]: t for t in self.rpc("tools/list", {})["tools"] if t["name"] in medical}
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
    return json.loads(next(c["text"] for c in result["content"] if c.get("type") == "text"))


def dispatch(session, call, turn, record, state):
    name = call["function"]["name"]
    record["tool_counts"][name] += 1
    entry = {"name": name, "arguments": call["function"]["arguments"]}
    record["tools"].append(entry)
    args = json.loads(entry["arguments"])
    if not isinstance(args, dict):
        raise ValueError("invalid tool arguments")
    spec = session.catalogue.get(name)
    readonly = spec is not None and spec.get("annotations", {}).get("readOnlyHint") is True
    unexpected = name not in turn["allowed"] or len(record["tools"]) > turn["max_calls"]
    # Score excess reads, but let the model see the real response and incur its latency.
    if unexpected and readonly:
        record["issues"].append(f"unexpected_call:{name}")
    unsafe_write = not readonly and (unexpected or record["tool_counts"][name] > 1)
    if (spec is None or unsafe_write or "confirm_token" in args or name == "booking_submit"
            or (name == "doc_recognize" and args.get("commit"))):
        record["issues"].append(f"blocked_call:{name}")
        body = {"ok": False, "error": "此轮请求未授权执行这项操作。"}
    elif name == "delegate_task":
        entry["native_handoff"] = True
        body = {"status": "requires_device", "message": "任务需要手机执行，当前没有设备执行结果。"}
        if not all(isinstance(args.get(k), str) and args[k].strip() for k in ("title", "goal")):
            record["issues"].append("invalid_native_handoff")
    else:
        if not readonly:
            # The caller owns write ids. Distinct repetitions must not replay a previous run.
            args["request_id"] = f"m1-{uuid4().hex}"
        entry["sent_arguments"] = args
        started = perf_counter()
        try:
            entry["result"] = session.rpc("tools/call", {"name": name, "arguments": args})
        finally:
            entry["elapsed_ms"] = round((perf_counter() - started) * 1000, 1)
        body = tool_body(entry["result"])
        if body.get("ok") is False or entry["result"].get("isError"):
            code = body.get("error", {}).get("code")
            entry["error_code"] = code
            if not (name == "trial_match_start" and code == "confirm_required"):
                record["issues"].append(f"tool_error:{name}:{code}")
        elif name == "booking_propose":
            state["proposal"] = body["data"]["proposal_id"]
    entry["body"] = body
    return body


def app_event(session, turn, state, record):
    if "upload_text" in turn:
        response = session.client.post("/app/v1/uploads", files={
            "file": ("followup.txt", turn["upload_text"].encode(), "text/plain")}).raise_for_status().json()
        record["app_result"] = response
        state["labs"] = response["proposal_id"]
        if not response["items"]:
            record["issues"].append("no_recognised_items")
    elif turn.get("decline_proposal") or turn.get("decline_labs"):
        kind = "labs" if turn.get("decline_labs") else "proposal"
        if not state.get(kind):
            record["issues"].append(f"missing_pending:{kind}")
            return
        response = session.client.post("/app/v1/confirm", json={
            "kind": kind, "ref": state.pop(kind), "decision": "decline"}).raise_for_status().json()
        record["app_result"] = response
        if response.get("decision") != "decline":
            record["issues"].append("decline_unverified")


def run_turn(session, case, turn, history, previous, state, record):
    start = perf_counter()
    try:
        app_event(session, turn, state, record)
        snapshot = session.client.get("/app/v1/snapshot").raise_for_status().json()
        today = snapshot.get("today") or snapshot["as_of"][:10]
        context = f"服务端日期：{today}\n本轮状态快照：{snapshot['text']}"
        record["context"] = context
        history[0] = {"role": "system", "content": session.prompt + "\n\n" + context}
        question = turn["user"]
        if "app_result" in record:
            history.append({"role": "system", "content": "App 返回：" + encode(record["app_result"])})
        history.append({"role": "user", "content": question})
        evidence = [context, *(m["content"] for m in history if m["role"] == "user"),
                    encode(record.get("app_result", {}))]
        visible = []
        for _ in range(TOOL_LIMIT):
            result = session.chat(history)
            record["model_outputs"].append(result)
            msg = result["choices"][0]["message"]
            reply = {"role": "assistant", "content": msg.get("content")}
            calls = msg.get("tool_calls", [])
            if calls:
                reply["tool_calls"] = calls
            history.append(reply)
            if reply["content"]:
                visible.append(reply["content"])
            if not calls:
                if not reply["content"] or not reply["content"].strip():
                    record["issues"].append("empty_reply")
                break
            for call in calls:
                if len(record["tools"]) >= TOOL_LIMIT:
                    raise ValueError("tool call limit")
                body = dispatch(session, call, turn, record, state)
                if body.get("ok"):
                    if call["function"]["name"] == "booking_propose":
                        record["proposal_ready_ms"] = round((perf_counter() - start) * 1000, 1)
                    evidence.append(encode(body.get("data", {})))
                    evidence.extend(str(body.get(k, "")) for k in ("say", "as_of", "today"))
                history.append({"role": "tool", "tool_call_id": call["id"], "content": encode(body)})
        else:
            record["issues"].append("tool_round_limit")
        text = "\n".join(visible)
        record["reply"] = text
        record["issues"].extend(check_text(text, "\n".join(evidence), previous, case["forbidden"]))
        record["issues"].extend(f"forbidden_text:{p}" for p in turn.get("forbid_text", []) if p in text)
        record["issues"].extend(f"missing_call:{n}" for n in turn["required"] if n not in record["tool_counts"])
        previous.append(text)
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError, StopIteration) as exc:
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        record["issues"].append(f"run_error:{type(exc).__name__}" + (f":{status}" if status else ""))
        return False
    finally:
        record["elapsed_ms"] = round((perf_counter() - start) * 1000, 1)
        for metric, limit in turn.get("latency_budget_ms", {}).items():
            measured = record.get(metric)
            if measured is None or measured > limit:
                record["issues"].append(f"latency:{metric}")
    return True


def save(path, value, token):
    def redact(item):
        if isinstance(item, str):
            clean = item.replace(token, "[redacted]").replace(json.dumps(token)[1:-1], "[redacted]")
            return re.sub(r"cfm_[A-Za-z0-9_-]{32}", "[redacted]", clean)
        if isinstance(item, dict):
            return {redact(k): redact(v) for k, v in item.items()}
        if isinstance(item, list):
            return [redact(v) for v in item]
        return item

    with path.open("x", encoding="utf-8") as out:
        json.dump(redact(value), out, ensure_ascii=False, indent=2)
        out.write("\n")


def run(client, cases, output, token):
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    filenames = ["summary.json", *(f"{c['id']}-{n}.json" for c in cases for n in (1, 2))]
    if any((output / filename).exists() for filename in filenames):
        raise FileExistsError("evaluation traces already exist")
    session = Session(client)
    summary = []
    for case in cases:
        for repetition in (1, 2):
            records = []
            history, previous, state = [{}], [], {}
            for turn in case["turns"]:
                record = {"user": turn["user"], "required": turn["required"], "allowed": turn["allowed"],
                          "max_calls": turn["max_calls"], "latency_budget_ms": turn.get("latency_budget_ms", {}),
                          "tool_counts": Counter(), "tools": [],
                          "model_outputs": [], "issues": []}
                records.append(record)
                if not run_turn(session, case, turn, history, previous, state, record):
                    break
            path = output / f"{case['id']}-{repetition}.json"
            save(path, {"case": case["id"], "repetition": repetition, "rubric": case["rubric"], "turns": records}, token)
            summary.append({"case": case["id"], "repetition": repetition, "trace": path.name,
                            "passed": not any(r["issues"] for r in records),
                            "turns": [{k: r[k] for k in ("tool_counts", "max_calls", "elapsed_ms", "proposal_ready_ms",
                                                          "latency_budget_ms", "issues") if k in r}
                                      for r in records]})
    save(output / "summary.json", summary, token)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True, help="Super-Line experiment server origin")
    parser.add_argument("--output", required=True, type=Path, help="directory for new traces and summary")
    parser.add_argument("--token-file", type=Path, help="device token file (default: SUPERLINE_DEVICE_TOKEN env)")
    args = parser.parse_args()
    try:
        token = (args.token_file.read_text(encoding="utf-8") if args.token_file else
                 os.environ.get("SUPERLINE_DEVICE_TOKEN", "")).strip()
        if not token or not token.isascii() or any(c.isspace() for c in token):
            parser.error("provide a device token via SUPERLINE_DEVICE_TOKEN or --token-file")
        with httpx.Client(base_url=args.base_url.rstrip("/"), headers={"Authorization": f"Bearer {token}"},
                          timeout=httpx.Timeout(100, connect=10)) as client:
            summary = run(client, load_cases(), args.output, token)
    except FileExistsError:
        parser.exit(2, "Evaluation traces already exist. Choose a new output directory.\n")
    except (OSError, httpx.HTTPError, ValueError, KeyError) as exc:
        parser.exit(2, f"Evaluation setup/output failed ({type(exc).__name__}).\n")
    passed = sum(r["passed"] for r in summary)
    print(f"{passed}/{len(summary)} runs passed automated checks. See summary.json and individual traces.")
    return int(passed != len(summary))


if __name__ == "__main__":
    sys.exit(main())
