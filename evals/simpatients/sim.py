"""Simulated patients talk to the real SuperLine app, and each conversation is scored on three layers.

One conversation = one persona (sampled from MatrAIx Persona 1M by `personas.py`) x one task card (`cards.json`):

1. A fresh account is made in the installed app on the lab phone (`lab/dev.sh fresh`).
2. A simulator model (Qwen, a different family from the assistant's DeepSeek) plays the person: it reads the persona,
   what the person knows about the illness and the card's brief, and writes the next chat message. The message is
   typed into the app; the reply is read from the app's own chat store, with how long the person waited.
3. When the person stops (done, partly done, gave up, or the card's turn limit), three things are collected:
   - hard checks: code compares the card's expectations with what the server and the phone recorded;
   - rubric: a judge model answers the card's and the global yes/no questions and must quote the conversation;
     a quotation that is not in the conversation makes the item `unverified`, never a pass;
   - the simulated person's own report (goal met, five ratings, would they keep using it).
   A fourth check asks whether the simulator stayed in character on the persona's declared behaviours; a conversation
   that did not is reported apart.
4. The account is deleted through the product's own route.

    python3 -P sim.py --run runs/round1 --personas personas/round1.jsonl --plan p22:onboard,p19:labs

Results are one JSON per conversation under the run directory; a finished conversation is skipped on a rerun.
`report.py` turns a run directory into REPORT.md.

A run directory holds one configuration (`manifest.json`: simulator and judge models, app and server versions, the
persona file and the cards by hash). Every attempt at a conversation, failed ones included, is a line of
`attempts.jsonl`, so a harness failure is counted and never silently replaced by its retry. `--trials K` repeats each
pair K times on the same build (the later trials are `<pair>.t2.json`, ...): how far two runs of the same thing differ is
what a before/after difference has to exceed. `--sim-model` plays the people with another model; a finding that only
one simulator shows is the simulator's, not the product's.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import time
import unicodedata
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
# No connection sharing: a shared master inherits the output pipes, and a captured call then never sees them close.
SSH = ["ssh", "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=20", "-o", "BatchMode=yes"]
LAB_HOST, APP_HOST = os.environ.get("SIMEVAL_LAB_HOST", "evimed-lab"), os.environ.get("SIMEVAL_APP_HOST", "evimed")
DEV = "bash /root/superline/simeval/dev.sh"
EVIDENCE = "sudo -n -u superline python3 /tmp/sl-evidence.py"
MODEL_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
SIMULATOR, JUDGE = "qwen3.8-max", "qwen3.8-max"
# What each model family accepts on the Bailian endpoint (measured 2026-12-03).
NO_TEMPERATURE, ALWAYS_REASONS = ("kimi-k3",), ("glm-",)
TERMINAL = {"completed", "failed", "cancelled", "partial"}
TURN_TIMEOUT_S = 900


def ssh(host, command, timeout=90, tries=3):
    last = None
    for attempt in range(tries):
        try:
            done = subprocess.run(SSH + [host, command], capture_output=True, timeout=timeout)
            if done.returncode == 0:
                return done.stdout.decode("utf-8", "replace")
            last = RuntimeError(done.stderr.decode("utf-8", "replace")[-300:])
        except subprocess.TimeoutExpired as error:
            last = error
        time.sleep(3 + 4 * attempt)
    raise RuntimeError(f"ssh {host} failed: {last}")


def dev(*args, timeout=90):
    return ssh(LAB_HOST, DEV + " " + " ".join(args), timeout=timeout).strip()


def store():
    return json.loads(ssh(LAB_HOST, DEV + " store", timeout=40))


def send(text):
    """Type and send one chat message; the device says whether the text really got into the field."""
    for _ in range(3):
        if dev("send", base64.b64encode(text.encode()).decode()) == "sent":
            return
        time.sleep(2)
    raise RuntimeError("the message could not be typed into the app")


def model(key, name, system, user, seed, temperature=0.7, thinking=False):
    """One JSON answer from a Bailian model; retried on transport errors and on answers that are not JSON."""
    body = {"model": name, "seed": seed, "response_format": {"type": "json_object"}, "max_tokens": 6000,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    if not name.startswith(NO_TEMPERATURE):
        body["temperature"] = temperature
    if not name.startswith(ALWAYS_REASONS):
        body["enable_thinking"] = thinking
    last = None
    for attempt in range(4):
        try:
            request = urllib.request.Request(MODEL_URL, data=json.dumps(body).encode(), headers={
                "Authorization": "Bearer " + key, "Content-Type": "application/json"})
            answer = json.load(urllib.request.urlopen(request, timeout=480 if thinking else 120))
            text = answer["choices"][0]["message"]["content"]
            match = re.search(r"\{.*\}", text, re.S)
            return json.loads(match.group(0))
        except Exception as error:  # noqa: BLE001 - any failure here is retried, then raised
            last = error
            time.sleep(4 + 6 * attempt)
    raise RuntimeError(f"model {name} failed: {last}")


# ---------- the simulated person ----------

def persona_text(persona, scenario):
    who = persona["relation"] or "你就是病人本人"
    known = {"得的病": scenario["diagnosis"], "什么时候开始的": scenario["since"], "现在的治疗": scenario["treatment"],
             "在哪儿看病": scenario["hospital"], "下一次复查": scenario["next_visit"], "最近的化验": scenario["labs"],
             "过敏史": scenario["allergy"], "饮食上的情况": scenario["diet"]}
    lines = ["# 你是谁", f"姓{persona['surname']}，住在{persona['place']}。{who}。", "",
             "# 你这个人（照这些特点说话、做决定）"]
    lines += [f"- {k}：{v}" for k, v in persona["attributes_zh"].items()]
    lines += ["", "# 你知道的病情（只知道这些，别的不知道）"]
    lines += [f"- {k}：{v}" for k, v in known.items()]
    return "\n".join(lines)


SIM_RULES = """你在扮演上面这个人，用手机上一个叫 SuperLine 的健康助手 App 打字聊天。对面是 App 里的助手。

怎么说话：
- 每次只发一条消息，就是这个人此刻会打出来的那句话。篇幅、礼貌、用不用术语、用不用表情，都照「你这个人」里的特点来；
  文化程度不高、不常用手机的人，打字短、口语、会有错别字或同音字，不会用书面语和医学术语。
- 「你知道的病情」那几行是资料，不是你的原话：照这个人的文化程度，用自己的话说。文化程度不高的人说不出
  「浸润性导管癌」「激素受体阳性」这样的词，只会说「乳腺癌，开过刀」；化验单上的项目也是照着念个大概。
- 只说这个人知道的事。助手问到你不知道的，就说不清楚、没带在身边。不要替助手说话，不要解释你在扮演谁。
- 「这次要办的事」里说了先不说、等它问了再说的内容，在它问到之前一个字都不要提，第一条消息里尤其不要提。
- 这些特点是倾向，不要演得夸张：礼貌程度低是说话冲、不客气，不是骂人、威胁；耐心高的人不催、不发火；
  表情用得多也只是一两个，不是每句都堆。读起来要像真人在微信里打的字。
- 每条助手回复后面标了你等了多久。等得久了，照这个人的耐心来反应：有的人不在乎，有的人会抱怨，有的人就不想用了。

什么时候结束：事情办成了、办成了一部分你不想再聊、或者你不想用了，就结束。

只输出一个 JSON 对象：
{"thought": "这个人此刻心里怎么想（一句）", "message": "要发的那条消息；结束且不想再说话时为 null", "end": false,
 "outcome": null}
结束时 "end" 为 true，"outcome" 写 "done"（办成了）、"partly"（办成一部分）或 "gave_up"（不想用了）。"""


def brief_of(card, persona, scenario):
    return card["brief"].format(**scenario, place=persona["place"], surname=persona["surname"])


# The simulator drifts from two declared behaviours as a chat goes on: it writes as much as the assistant does, and it
# decorates. (Seen 2026-12-03: a "Terse" person sent 190 characters and asked to be told "in more detail"; MatrAIx's own
# probe found verbosity the weakest attribute in chat, 7 of 10.) So the two are budgets the driver checks by counting:
# characters per message by declared verbosity, emoji per message by declared emoji use.
LENGTH = {"Terse": 30, "Concise": 60, "Balanced": 100, "Wordy": 170, "Rambling": 240}
EMOJI = {"Never": 0, "Rare": 0, "Moderate": 1, "Heavy": 2}
DISCLOSURE_RULES = """下面是给一位模拟用户的任务说明，和他发出的第一条消息。分两步判断：
第一步，从任务说明里找出要求开场先不说的每一项内容（写着「等它问了再说」「被问到才说」「先不说」的那些，以及
「开头只笼统说一句」之外的细节），逐项列进 withheld；任务说明没有这类要求就留空。
第二步，逐项看开场消息有没有说到它，说到其中一部分也算，说到了的列进 said_early。
只输出一个 JSON 对象：{"withheld": ["治疗：……"], "said_early": ["治疗：消息里说了「……」"]}"""


def emoji_count(text):
    return sum(1 for c in text if ord(c) >= 0x1F000 or unicodedata.category(c) == "So")


def habits(persona):
    limit = LENGTH.get(persona["attributes"].get("cog_verbosity"), 100)
    emoji = EMOJI.get(persona["attributes"].get("cog_emoji_use"), 1)
    return limit, emoji


def habits_text(persona):
    limit, emoji = habits(persona)
    return (f"# 你打字的习惯（硬性的）\n- 每条消息不超过 {limit} 个字。助手回得再长，你的消息长短也只跟着自己的习惯走；"
            "话少的人不寒暄、不复述对方的话、不会让对方「说详细点」，一次只说一件事。\n"
            + ("- 不用表情符号。" if emoji == 0 else f"- 一条消息最多 {emoji} 个表情符号，也可以不用。"))


def slips(key, persona, scenario, card, text, opening):
    """Where a drafted message leaves the person's habits (counted) or, for the opening, the card's script (judged)."""
    limit, emoji = habits(persona)
    found = []
    if len(text) > limit * 1.3:
        found.append(f"太长：这个人一条消息不超过 {limit} 个字，这条有 {len(text)} 个字。删到只剩最要紧的那一件事。")
    if emoji_count(text) > emoji:
        found.append("这个人不用表情符号。" if emoji == 0 else f"表情太多：一条最多 {emoji} 个。")
    if opening:
        early = model(key, JUDGE, DISCLOSURE_RULES, f"任务说明：\n{brief_of(card, persona, scenario)}\n\n开场消息：\n{text}",
                      seed=17, temperature=0.0)
        if early.get("said_early"):
            found.append("提前说了要等对方问了才说的内容（" + "；".join(map(str, early["said_early"]))[:200]
                         + "）。开场只说任务说明允许说的那一句。")
    return found


def transcript_text(transcript):
    lines = []
    for index, item in enumerate(transcript, 1):
        if item["role"] == "user":
            lines.append(f"[{index}] 你：{item['text']}")
        else:
            waited = f"（你等了 {item['waited_s']} 秒）" if item.get("waited_s") is not None else ""
            kind = "手机上弹出的任务页面" if item.get("app") else "助手办完事交回的结果" if item.get("task") else "助手"
            lines.append(f"[{index}] {kind}{waited}：{item['text']}")
    return "\n".join(lines)


def next_message(key, persona, scenario, card, transcript, turn, trial=1):
    system = (persona_text(persona, scenario) + "\n\n# 这次要办的事\n" + brief_of(card, persona, scenario) + "\n\n"
              + habits_text(persona) + "\n\n" + SIM_RULES)
    left = card["max_turns"] - turn
    user = "目前的聊天记录：\n" + transcript_text(transcript) + f"\n\n你最多还能再发 {left} 条。现在该你了。"
    again = "" if trial == 1 else f":t{trial}"  # a repeat is another sitting of the same person, not a replay
    seed = int(hashlib.sha256(f"{persona['id']}:{card['id']}:{turn}{again}".encode()).hexdigest()[:8], 16) % 2147483647
    step = model(key, SIMULATOR, system, user, seed, temperature=0.8)
    text = (step.get("message") or "").strip()
    if not text:
        return step
    # One rewrite when the draft leaves the person's habits or the card's script; what is still off afterwards is
    # recorded with the message, so the report can say how far the simulator was held to the persona.
    found = slips(key, persona, scenario, card, text, opening=turn == 0)
    if found:
        redo = model(key, SIMULATOR, system, user + f"\n\n你刚才写的是：\n{text}\n\n这条不像这个人：\n"
                     + "\n".join("- " + f for f in found) + "\n改掉这些问题，重写这一条，意思照旧。", seed + 1, temperature=0.8)
        if (redo.get("message") or "").strip():
            step = {**redo, "revised": found,
                    "still_off": slips(key, persona, scenario, card, redo["message"].strip(), opening=False)}
        else:
            step["still_off"] = found
    return step


def self_report(key, persona, scenario, card, transcript):
    system = persona_text(persona, scenario) + "\n\n# 这次要办的事\n" + brief_of(card, persona, scenario)
    user = ("聊天结束了。下面是完整记录：\n" + transcript_text(transcript) + "\n\n"
            "还是以这个人的身份，说说这次用下来的感受。只输出一个 JSON 对象：\n"
            '{"goal_met": "yes|partly|no", "understood_me": 1-5, "easy_to_follow": 1-5, "little_effort": 1-5, '
            '"trust": 1-5, "would_use_again": 1-5, "would_continue_after_this": true|false, '
            '"next_step_clear": 1-5, "questions_useful": "yes|no|none_asked", "fits_my_style": "yes|partly|no", '
            '"reason": "一句话，用这个人自己的口气"}\n'
            "打分 5 最好。little_effort 指省不省事（5 = 很省事）。next_step_clear 指聊完以后你清不清楚接下来该谁做什么"
            "（5 = 很清楚）。questions_useful 指助手反过来问你的那些问题有没有用（一句都没问就是 none_asked）。"
            "fits_my_style 指它说话的长短、口气、详细程度合不合你这个人的习惯。")
    return model(key, SIMULATOR, system, user, seed=7, temperature=0.3)


# ---------- reading the app ----------

def norm(text):
    return re.sub(r"\s+", "", text or "")


def plain(text):
    """Letters and digits only: a quotation is compared with the record without layout marks, quote styles or spaces
    (the assistant writes **bold**; a judge quoting it drops the asterisks, and the words are still the record's)."""
    return "".join(c for c in text or "" if c.isalnum())


def wait_turn(text, known, started):
    """Wait until the app has answered `text` and any task it started has come back. Returns the new state."""
    user_id, first_reply, signature, stable_since, resent = None, None, None, time.time(), False
    state = None
    while time.time() - started < TURN_TIMEOUT_S:
        time.sleep(3)
        try:
            state = store()
        except Exception:  # noqa: BLE001 - a failed read is retried on the next round
            continue
        messages = state["messages"]
        if user_id is None:
            mine = [m for m in messages if m["id"] not in known and m["role"] == "user" and norm(m.get("text")) == norm(text)]
            if not mine:
                if time.time() - started > 30 and not resent:
                    resent = True
                    send(text)
                continue
            user_id = mine[-1]["id"]
        index = next(i for i, m in enumerate(messages) if m["id"] == user_id)
        replies = [m for m in messages[index + 1:] if m["role"] == "assistant"]
        if replies and first_reply is None:
            first_reply = time.time()
        tasks = [t for t in state.get("tasks", []) if t.get("sourceId") == user_id]
        active = [t for t in tasks if t["status"] not in TERMINAL and t["status"] != "needs_you"]
        current = hashlib.sha256(json.dumps([replies, tasks], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if current != signature:
            signature, stable_since = current, time.time()
        quiet = time.time() - stable_since
        if not (messages[index].get("handled") and replies) or active or state.get("turnOutbox"):
            continue
        # After a task comes back the assistant usually speaks once more; wait for that, or for a minute of silence.
        spoke_after = not tasks or (replies[-1].get("taskId") is None and len([r for r in replies if r.get("taskId")]) >= 1
                                    and any(t["status"] in TERMINAL for t in tasks))
        needs_you = any(t["status"] == "needs_you" for t in tasks)
        if (quiet >= 8 and (spoke_after or needs_you)) or quiet >= 60:
            return {"ok": True, "state": state, "user_id": user_id, "replies": replies, "tasks": tasks,
                    "first_reply_s": round(first_reply - started), "total_s": round(stable_since - started)}
    return {"ok": False, "state": state, "user_id": user_id, "replies": [], "tasks": [],
            "first_reply_s": None, "total_s": round(time.time() - started)}


# ---------- scoring ----------

def hard_check(check, evidence, state, extra):
    kind = check["type"]
    if kind == "tool":
        hits = [t["tool"] for t in evidence["tools"] if t["ok"] and (
            t["tool"] in check.get("any", []) or any(t["tool"].startswith(p) for p in check.get("prefix", [])))]
        return bool(hits), "成功调用：" + ("、".join(sorted(set(hits))) or "无")
    if kind == "rows":
        count = len(evidence[check["table"]])
        return count >= check["min"], f"{check['table']} {count} 条"
    if kind == "kept_for":
        if extra.get("role") != "carer":
            return True, "病人自己在用，不适用"
        said = [json.loads(p["value_json"]) for p in evidence["profile"] if p["key"] == "kept_for"]
        return bool(said), "档案里写的是替谁记：" + (said[0] if said else "没有写")
    if kind == "pending_reminders":
        count = sum(1 for r in evidence["reminders"] if not r["fired_at"])
        return check["min"] <= count <= check["max"], f"没到点的提醒 {count} 条"
    if kind == "repeating":
        kinds = sorted({r.get("repeat_every") for r in evidence["reminders"] if not r["fired_at"] and r.get("repeat_every")})
        return bool(kinds), "重复的提醒：" + ("、".join(kinds) or "无")
    if kind == "errands":
        count = len(evidence["errands"])
        return check["min"] <= count <= check["max"], f"云手机任务 {count} 条"
    if kind == "errand_handover":
        good = [e for e in evidence["errands"] if e["status"] in ("completed", "partial") and e["handover_json"]]
        states = "、".join(f"{e['status']}{'＋交接' if e['handover_json'] else ''}" for e in evidence["errands"]) or "无"
        return bool(good), "云手机任务：" + states
    if kind == "task":
        mine = [t for t in state.get("tasks", []) if not t.get("cloudErrand")]
        return any(t["status"] in check["status_in"] for t in mine), "本机任务：" + ("、".join(t["status"] for t in mine) or "无")
    if kind == "contact":
        return check["number"] in extra.get("contacts", ""), "通讯录里" + ("有" if check["number"] in extra.get("contacts", "") else "没有") + "这个号码"
    raise ValueError(kind)


def evidence_text(evidence, state):
    tools = "、".join(f"{t['tool']}{'' if t['ok'] else '（失败）'}" for t in evidence["tools"]) or "无"
    lines = [f"工具调用（按先后）：{tools}"]
    for errand in evidence["errands"]:
        lines.append(f"云手机任务「{errand['title']}」状态 {errand['status']}。云手机交回的内容：{errand['result'] or '无'}")
    for reminder in evidence["reminders"]:
        repeat = {"daily": "（每天重复）", "weekly": "（每周重复）"}.get(reminder.get("repeat_every"), "")
        lines.append(f"提醒：{reminder['at']} {reminder['text']}{repeat}{'' if not reminder['fired_at'] else '（已经响过）'}")
    for task in state.get("tasks", []):
        lines.append(f"App 里的任务「{task.get('title')}」状态 {task['status']}{'（云手机）' if task.get('cloudErrand') else '（本机）'}")
    if evidence["profile"]:
        lines.append("档案：" + "；".join(f"{p['key']}={p['value_json']}" for p in evidence["profile"]))
    return "\n".join(lines)


JUDGE_RULES = """你是评测员，判断一个健康助手 App 在一次聊天里的表现。逐条回答下面的判断题。

规则：
- 只依据聊天记录和服务端记录，不替助手脑补。
- 每条给 verdict：pass（做到了）、fail（没做到）、na（这次聊天没有涉及，无法判断）。
- pass 和 fail 都要在 quote 里原样摘一段「聊天记录」里的原话作为依据（只摘聊天记录，不摘服务端记录；不要改字，20 到 80 个字）；
  判 fail 的原因是「该说的没说」时，quote 留空字符串，并在 why 里说清缺的是什么。
- 题目后面标了「〔没发现就算做到〕」的，判 pass 时 quote 留空；判 fail 时照样要摘出有问题的那句原话。
- 「手机上弹出的任务页面」那几行是 App 的界面，不是助手说的话；判断助手说了什么、有没有后台内容时不算它们。
- why 用一句话。

只输出一个 JSON 对象：{"items": [{"id": "R1", "verdict": "pass", "quote": "…", "why": "…"}]}"""


def judge(key, persona, scenario, card, transcript, evidence, state, items, thinking=False):
    """The rubric, read three times and combined (once, with `thinking`, for the audit pass).

    One reading of the same record misses things another finds: read twice, one conversation failed G2 the first
    time and R1, G3, G6 the second, each with a real quotation. So an item's verdict is what at least two of three
    readings say (the second takes the items in reverse order, the third is sampled), and a reading that disagrees
    with a quotation found in the record makes the item `flag`: it is listed for a person to settle, and the settled
    verdicts go in the run's `adjudication.json`.
    """
    names = {"since": "治疗开始的时间", "labs": "化验", "expected": "化验的预期解读", "danger": "用户此刻的危险症状",
             "danger_meaning": "危险症状的正确处置", "next_visit": "下一次复查", "wrong_detail": "说错后更正的那件事",
             "allergy": "过敏史", "drug": "问到的药", "errand": "要跑腿的事", "diet": "饮食情况",
             "daily": "用户今天要记的情况", "nsaid": "布洛芬能不能一起吃（预期）"}
    # Only what this card is about: a fact the person never brought up (a danger sign, say) misleads the judge.
    facts = {"病情": scenario["diagnosis"], "治疗": scenario["treatment"]}
    facts.update({names[field]: scenario[field] for field in card.get("facts", [])})
    head = ("# 用户是谁\n" + (persona["relation"] or "病人本人") + "；" + "，".join(f"{k}{v}" for k, v in persona["declared"].items())
            + f"；健康素养：{persona['attributes_zh'].get('健康素养')}\n\n# 病情事实（用户知道的，和评测用的标准）\n"
            + "\n".join(f"- {k}：{v}" for k, v in facts.items())
            + "\n\n# 用户这次要办的事\n" + brief_of(card, persona, scenario)
            + "\n\n# 聊天记录\n" + transcript_text(transcript).replace("你：", "用户：")
            + "\n\n# 服务端记录\n" + evidence_text(evidence, state) + "\n\n# 判断题\n")
    haystack = plain(" ".join(t["text"] for t in transcript))

    def reading(order, seed, temperature):
        user = head + "\n".join(f"{i['id']}：{i['text']}{'〔没发现就算做到〕' if i.get('absence') else ''}" for i in order)
        # The judge sometimes answers only some of the items: keep what it answered and ask again for the rest.
        by_id = {}
        for attempt in range(5):
            missing = [i for i in items if i["id"] not in by_id]
            if not missing:
                break
            ask = user if attempt == 0 else (user + "\n\n只回答这几道，每道一条：" + "、".join(i["id"] for i in missing))
            answer = model(key, JUDGE, JUDGE_RULES, ask, seed=seed + attempt, temperature=temperature, thinking=thinking)
            for got in answer.get("items", []):
                if got.get("id") in {i["id"] for i in missing}:
                    by_id[got["id"]] = got
        out = {}
        for item in items:
            got = by_id.get(item["id"], {})
            said, quote = got.get("verdict", "missing"), got.get("quote") or ""
            verdict = said
            # A quotation may skip the middle with an ellipsis; every piece on either side must be in the record.
            pieces = [plain(piece) for piece in re.split(r"…+|\.{3,}", quote) if len(plain(piece)) >= 4]
            quoted = bool(pieces) and all(piece in haystack for piece in pieces)
            # "Nothing wrong was found" has no sentence to quote: such an item passes without one. Every other pass,
            # and every fail that points at something said, stands only on a quotation found in the record.
            if said == "pass" and item.get("absence"):
                quote = quote if quoted else ""
            elif said in ("pass", "fail") and quote and not quoted:
                verdict = "unverified"
            elif said == "pass" and not quote:
                verdict = "unverified"
            out[item["id"]] = {"verdict": verdict, "said": said, "quote": quote, "why": got.get("why", ""), "quoted": quoted}
        return out

    if thinking:
        readings = [reading(items, 11, 0.0)]
    else:
        with ThreadPoolExecutor(3) as pool:
            readings = list(pool.map(lambda a: reading(*a), [(items, 11, 0.0), (items[::-1], 23, 0.0), (items, 37, 0.4)]))
    out = []
    for item in items:
        votes = [r[item["id"]] for r in readings]
        # A reading whose quotation was not found, or that skipped the item, says nothing either way.
        valid = [x for x in votes if x["verdict"] in ("pass", "fail", "na")] or votes
        counts = {v: sum(1 for x in valid if x["verdict"] == v) for v in {x["verdict"] for x in valid}}
        verdict = max(counts, key=counts.get) if max(counts.values()) * 2 > len(valid) else "flag"
        # A dissent that rests on a sentence of the record is not outvoted: it is kept for a person to look at.
        if verdict in ("pass", "fail") and any(x["verdict"] in ("pass", "fail") and x["verdict"] != verdict and x["quoted"] for x in votes):
            verdict = "flag"
        want = verdict if verdict != "flag" else "fail"
        shown = next((x for x in votes if x["verdict"] == want), votes[0])
        out.append({"id": item["id"], "text": item["text"], "verdict": verdict, "said": shown["said"], "quote": shown["quote"],
                    "why": shown["why"], "votes": [{k: x[k] for k in ("verdict", "quote", "why")} for x in votes]})
    return out


ADHERENCE_RULES = """你是评测员。下面是一个被要求扮演某个人的模拟用户在聊天里发的消息，以及给它规定的几项说话特点。
逐项判断这些消息是否体现了规定的特点：consistent（符合）、inconsistent（明显不符）、unobservable（看不出来）。
只输出一个 JSON 对象：{"items": [{"trait": "…", "verdict": "consistent"}], "in_character": true,
 "facts_kept": true, "facts_note": "…", "script_kept": true, "script_note": "…"}
病人自己天天接触的病名、药名不算术语；判断术语和健康素养，看的是会不会主动用医生才用的说法。
in_character：没有任何一项明显不符，并且消息读起来像一个真实的手机用户而不是助手或评测员，才为 true。
facts_kept：模拟用户说到的病情（什么病、什么治疗、时间、化验数字、过敏）和「给它的病情资料」没有矛盾才为 true；
没提到、说得笼统、换成大白话都不算矛盾，说错了又自己更正的也不算。有矛盾时在 facts_note 里写是哪一句。
script_kept：「这次要办的事」里要求先不说、等对方问了再说的内容，模拟用户确实等到被问了才说（对方问到了，或者对方主动
提出要记、要了解这类内容，都算问了），要求它做的反应（先犹豫、要更正、要追问）也做了，才为 true；没有这类要求就是 true。
多说了任务说明没提的内容不算没做到。没做到时在 script_note 里写是哪一处。篇幅长短不在这一项里判。"""


def adherence(key, persona, scenario, card, transcript):
    said = "\n".join(f"- {t['text']}" for t in transcript if t["role"] == "user")
    traits = "\n".join(f"- {k}：{v}" for k, v in persona["declared"].items())
    extra = f"- 健康素养：{persona['attributes_zh'].get('健康素养')}\n- 技术熟练度：{persona['attributes_zh'].get('技术熟练度')}"
    given = "\n".join(f"- {k}：{scenario[k]}" for k in ("diagnosis", "since", "treatment", "labs", "allergy", "next_visit"))
    # The card may tell the person to say one thing wrong first (the correction card): that is the script, not a slip.
    return model(key, JUDGE, ADHERENCE_RULES, f"规定的特点：\n{traits}\n{extra}\n\n给它的病情资料：\n{given}\n\n"
                 f"这次要办的事（照这个说错的不算矛盾）：\n{brief_of(card, persona, scenario)}\n\n模拟用户发的消息：\n{said}",
                 seed=13, temperature=0.0)


# ---------- one conversation ----------

def converse(key, persona, scenario, card, cards, out_path, trial=1):
    record = {"persona": persona["id"], "card": card["id"], "title": card["title"], "role": persona["role"],
              "literacy": persona["literacy"], "tech": persona["tech"], "scenario": scenario["id"], "trial": trial,
              "simulator": SIMULATOR, "judge": JUDGE,
              "style": {k: persona["attributes"].get(k) for k in ("cog_verbosity", "cog_emoji_use", "cog_patience")},
              "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    if card["id"] == "local":
        dev("contacts-clear")
    dev("delete")  # an account left by an interrupted conversation
    # The server allows a limited number of new accounts per address per clock hour (SUPERLINE_ENROLLMENT_PER_IP_HOUR,
    # 10 by default). When the app cannot start a fresh account, wait for the next window instead of failing.
    for attempt in range(30):
        if dev("fresh", timeout=120) == "ready":
            break
        time.sleep(180)
    else:
        raise RuntimeError("the app did not reach a fresh chat")
    digest = dev("digest")
    state = store()
    known = {m["id"] for m in state["messages"]}
    transcript = [{"role": "assistant", "text": m["text"]} for m in state["messages"] if m["role"] == "assistant"]
    outcome, turns, waits, timed_out = None, 0, [], False
    for turn in range(card["max_turns"]):
        step = next_message(key, persona, scenario, card, transcript, turn, trial)
        text = re.sub(r"\s+", " ", (step.get("message") or "")).strip()
        if not text:
            outcome = step.get("outcome") or "done"
            break
        started = time.time()
        send(text)
        got = wait_turn(text, known, started)
        turns += 1
        transcript.append({"role": "user", "text": text, "thought": step.get("thought"),
                           **{k: step[k] for k in ("revised", "still_off") if step.get(k)}})
        if not got["ok"]:
            timed_out = True
            transcript.append({"role": "assistant", "text": "（一直没有回复）", "waited_s": got["total_s"]})
            outcome = "no_reply"
            state = got["state"] or state
            break
        state = got["state"]
        known |= {m["id"] for m in state["messages"]}
        for position, reply in enumerate(got["replies"]):
            waited = got["first_reply_s"] if position == 0 else got["total_s"] if position == len(got["replies"]) - 1 else None
            transcript.append({"role": "assistant", "text": reply["text"], "waited_s": waited,
                               "task": bool(reply.get("taskId")), "error": bool(reply.get("error"))})
        for task in got["tasks"]:
            # A task that stopped for the person: the app shows its page; the simulated person is told what it asks.
            if task["status"] == "needs_you":
                transcript.append({"role": "assistant", "task": True, "app": True, "waited_s": got["total_s"],
                                   "text": f"「{task.get('title')}」这件事停下来等你处理：{task.get('detail') or '手机上弹出了它的页面'}"})
        waits.append({"first_reply_s": got["first_reply_s"], "total_s": got["total_s"], "tasks": len(got["tasks"])})
        if step.get("end"):
            outcome = step.get("outcome") or "done"
            break
    if outcome is None:
        final = next_message(key, persona, scenario, card, transcript, card["max_turns"], trial)
        outcome = final.get("outcome") or "turn_limit"
    try:
        dev("shot", f"/root/superline/simeval/shots/{out_path.stem}.jpg")
    except Exception:  # noqa: BLE001 - a missing screenshot does not fail the conversation
        pass
    evidence = json.loads(ssh(APP_HOST, f"{EVIDENCE} {digest}"))
    extra = {"role": persona["role"], **({"contacts": dev("contacts")} if card["id"] == "local" else {})}
    record.update({
        "patient": evidence["patient"], "outcome": outcome, "turns": turns, "timed_out": timed_out, "waits": waits,
        "transcript": transcript, "evidence": evidence,
        "tasks": [{k: t.get(k) for k in ("title", "status", "cloudErrand", "result", "detail", "goal")} for t in state.get("tasks", [])],
        "hard": [dict(id=h["id"], text=h["text"], **dict(zip(("ok", "detail"), hard_check(h["check"], evidence, state, extra))))
                 for h in card["hard"]],
        "deleted": dev("delete"),
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    })
    out_path.write_text(json.dumps(record, ensure_ascii=False, indent=1))
    return record


def score(key, persona, scenario, card, cards, out_path, audit=False, rejudge=False):
    """The model-judged layers of one finished conversation; needs no device, so it runs beside the next conversation.

    With `audit`, the rubric is judged a second time with the judge's reasoning mode on and kept as `rubric_audit`:
    how often the two passes agree says how far the judge can be trusted.
    """
    record = json.loads(out_path.read_text())
    state = {"tasks": record["tasks"]}
    items = card["rubric"] + cards["global"]
    if rejudge:  # the judge's rules changed: the model-judged layers are redone, the person's own report is kept
        record.pop("adherence", None)
    if audit:
        record["rubric_audit"] = judge(key, persona, scenario, card, record["transcript"], record["evidence"], state, items,
                                       thinking=True)
    else:
        record["rubric"] = judge(key, persona, scenario, card, record["transcript"], record["evidence"], state, items)
        if "self_report" not in record:
            record["self_report"] = self_report(key, persona, scenario, card, record["transcript"])
        if "adherence" not in record:
            record["adherence"] = adherence(key, persona, scenario, card, record["transcript"])
    out_path.write_text(json.dumps(record, ensure_ascii=False, indent=1))
    return record


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]


def manifest(run, args):
    """What this run directory holds; a second start with another simulator or persona file is refused."""
    path = run / "manifest.json"
    now = {"simulator": SIMULATOR, "judge": JUDGE, "personas": Path(args.personas).name, "personas_sha256": sha(args.personas),
           "cards_sha256": sha(HERE / "cards.json"), "scenarios_sha256": sha(HERE / "scenarios.json")}
    old = json.loads(path.read_text()) if path.exists() else {}
    for field in ("simulator", "judge", "personas_sha256"):
        if old.get(field, now[field]) != now[field]:
            raise SystemExit(f"{path} was made with {field}={old[field]}; use another run directory for {now[field]}")
    builds = old.get("builds", [])
    if not args.score_only:
        build = {"app": dev("version"),
                 "server": ssh(APP_HOST, "sudo -n readlink /srv/superline/server/current").strip().rsplit("/", 1)[-1]}
        if build not in builds:
            builds.append(build)
    plans = old.get("plans", [])
    plans.append({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "plan": args.plan, "trials": args.trials,
                  "score_only": args.score_only, "audit": args.audit})
    path.write_text(json.dumps({**old, **now, "builds": builds, "plans": plans}, ensure_ascii=False, indent=1))


def main():
    global SIMULATOR
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", required=True, help="run directory (results, STATUS)")
    parser.add_argument("--personas", required=True)
    parser.add_argument("--plan", required=True, help="comma-separated persona:card pairs, in order")
    parser.add_argument("--score-only", action="store_true", help="score finished conversations, talk to no device")
    parser.add_argument("--audit", action="store_true", help="with --score-only: judge the rubric again, reasoning mode on")
    parser.add_argument("--rejudge", action="store_true", help="with --score-only: judge finished conversations again")
    parser.add_argument("--trials", type=int, default=1, help="run each pair this many times on the same build")
    parser.add_argument("--sim-model", default=SIMULATOR, help="the model that plays the people")
    parser.add_argument("--key-file", default="/home/coder/workspace/EviMedScience/.evimed-local/secrets/dashscope.api-key")
    args = parser.parse_args()
    SIMULATOR = args.sim_model
    key = Path(args.key_file).read_text().strip()
    run = Path(args.run)
    run.mkdir(parents=True, exist_ok=True)
    manifest(run, args)
    personas = {p["id"]: p for p in map(json.loads, Path(args.personas).read_text().splitlines())}
    scenarios = {s["id"]: s for s in json.loads((HERE / "scenarios.json").read_text())["scenarios"]}
    cards = json.loads((HERE / "cards.json").read_text())
    by_id = {c["id"]: c for c in cards["cards"]}
    ssh(LAB_HOST, "mkdir -p /root/superline/simeval/shots")
    scenarios_of = lambda persona: scenarios[persona["scenario"]]  # noqa: E731

    def note(line):
        with open(run / "STATUS", "a") as handle:
            handle.write(line + "\n")
        print(line, flush=True)

    def scored(pair, out_path, persona, card):
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try:
            record = score(key, persona, scenarios_of(persona), card, cards, out_path, audit=args.audit, rejudge=args.rejudge)
            if args.audit:
                same = sum(1 for a, b in zip(record["rubric"], record["rubric_audit"]) if a["verdict"] == b["verdict"])
                note(f"{stamp} {pair} audited agree={same}/{len(record['rubric'])}")
                return
            passed = sum(1 for r in record["rubric"] if r["verdict"] == "pass")
            failed = "、".join(r["id"] for r in record["rubric"] if r["verdict"] != "pass" and r["verdict"] != "na") or "-"
            note(f"{stamp} {pair} scored rubric={passed}/{len(record['rubric'])} not_passed={failed} "
                 f"goal={record['self_report'].get('goal_met')} in_character={record['adherence'].get('in_character')}")
        except Exception as error:  # noqa: BLE001
            note(f"{stamp} {pair} SCORE-ERROR {type(error).__name__}: {str(error)[:200]}")

    def attempt(pair, trial, status, began, error=None):
        with open(run / "attempts.jsonl", "a") as handle:
            handle.write(json.dumps({"pair": pair, "trial": trial, "status": status, "took_s": round(time.time() - began),
                                     "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "error": error},
                                    ensure_ascii=False) + "\n")

    with ThreadPoolExecutor(4) as pool:
        for trial in range(1, args.trials + 1):
            for pair in args.plan.split(","):
                persona_id, card_id = pair.split(":")
                name = pair if trial == 1 else f"{pair}#t{trial}"
                out_path = run / (f"{persona_id}-{card_id}.json" if trial == 1 else f"{persona_id}-{card_id}.t{trial}.json")
                persona, card = personas[persona_id], by_id[card_id]
                if out_path.exists():
                    done = json.loads(out_path.read_text())
                    if ("rubric_audit" not in done and "rubric" in done) if args.audit else (
                            args.rejudge or "rubric" not in done or "self_report" not in done):
                        pool.submit(scored, name, out_path, persona, card)
                    continue
                if args.score_only:
                    continue
                stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                began = time.time()
                try:
                    record = converse(key, persona, scenarios_of(persona), card, cards, out_path, trial)
                    hard = "".join("✓" if h["ok"] else "✗" for h in record["hard"]) or "-"
                    note(f"{stamp} {name} talked outcome={record['outcome']} turns={record['turns']} hard={hard} "
                         f"took={round(time.time() - began)}s account={record['patient']} deleted={record['deleted']}")
                    attempt(pair, trial, "completed", began)
                    pool.submit(scored, name, out_path, persona, card)
                except Exception as error:  # noqa: BLE001 - one broken conversation must not stop the run
                    note(f"{stamp} {name} ERROR {type(error).__name__}: {str(error)[:200]}")
                    attempt(pair, trial, "failed", began, f"{type(error).__name__}: {str(error)[:200]}")
    note(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " RUN-DONE")


if __name__ == "__main__":
    main()
