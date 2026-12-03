"""Turn a run directory of `sim.py` into REPORT.md (Chinese, for the product owner).

    python3 -P report.py runs/round2 [--compare runs/earlier] [--personas personas/round1.jsonl]

The findings stay apart, as in the MatrAIx reporting contract: what the product did (hard checks, rubric, outcome),
how the simulated person behaved (turns, questions, self-report), whether the simulator stayed the person it was given
(fidelity), and what the harness itself failed to run (attempts). A rate is printed with its 95% Wilson interval, so a
difference smaller than the interval is not read as a finding.

With --compare, conversations with the same persona and card in both runs are laid side by side: this is the paired
reading used to tune the product (same person, same task, another build) or to check a finding against another
simulator model (same person, same task, same build).
"""
import argparse
import json
import math
import statistics
import unicodedata
from pathlib import Path

ROLE = {"patient": "本人", "carer": "家属"}
LEVEL = {"low": "低", "high": "中高"}
OUTCOME = {"done": "办成", "partly": "办成一部分", "gave_up": "不想用了", "no_reply": "没等到回复", "turn_limit": "到轮数上限"}
STATUS = {"resolved": "办成", "partially_resolved": "办成一部分", "unresolved": "没办成", "abandoned": "用户放弃",
          "blocked": "没有回复"}
RATINGS = [("understood_me", "懂我"), ("easy_to_follow", "好懂"), ("little_effort", "省事"), ("trust", "信任"),
           ("would_use_again", "还会用"), ("next_step_clear", "下一步清楚")]
SHORT, LONG = {"Terse", "Concise"}, {"Wordy", "Rambling"}
FEW, MANY = {"Never", "Rare"}, {"Moderate", "Heavy"}


def load(run, personas=None):
    """Scored conversations of a run. A `flag` (the judge's readings disagreed, each on a quotation) takes the verdict
    a person wrote into the run's `adjudication.json` ({"p12-onboard:G2": {"verdict": "fail", "note": "..."}})."""
    rows = [(p.name.removesuffix(".json"), json.loads(p.read_text())) for p in sorted(Path(run).glob("p*-*.json"))]
    settled = json.loads((Path(run) / "adjudication.json").read_text()) if (Path(run) / "adjudication.json").exists() else {}
    for name, row in rows:
        for item in row.get("rubric", []):
            ruling = settled.get(f"{name}:{item['id']}")
            if ruling:
                item.update(verdict=ruling["verdict"], settled=ruling.get("note", ""))
    rows = [row for _, row in rows if "rubric" in row]
    for row in rows:
        row.setdefault("trial", 1)
        if "style" not in row and personas and row["persona"] in personas:
            row["style"] = {k: personas[row["persona"]]["attributes"].get(k) for k in ("cog_verbosity", "cog_emoji_use")}
    return rows


def rubric_counts(row):
    judged = [r for r in row["rubric"] if r["verdict"] != "na"]
    return sum(1 for r in judged if r["verdict"] == "pass"), len(judged)


def mean(values):
    values = [v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return f"{statistics.mean(values):.1f}" if values else "-"


def rate(flags):
    flags = list(flags)
    return f"{sum(flags)}/{len(flags)}" if flags else "-"


def wilson(passed, total):
    """A proportion with its 95% Wilson interval, as text."""
    if not total:
        return "-"
    z, p = 1.96, passed / total
    centre = (p + z * z / (2 * total)) / (1 + z * z / total)
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / (1 + z * z / total)
    return f"{passed}/{total}（{p:.0%}，95% 区间 {max(0, centre - half):.0%}–{min(1, centre + half):.0%}）"


def status_of(row):
    """The outcome bucket, decided from records first: the hard checks, then how the person ended the chat."""
    hard_ok = all(h["ok"] for h in row["hard"])
    if row["outcome"] == "no_reply":
        return "blocked"
    if row["outcome"] == "gave_up":
        return "abandoned"
    if hard_ok and row["outcome"] == "done":
        return "resolved"
    if hard_ok or row["outcome"] in ("done", "partly"):
        return "partially_resolved"
    return "unresolved"


def has_emoji(text):
    return any(ord(c) >= 0x1F000 or unicodedata.category(c) == "So" for c in text)


def said(row, role):
    return [t["text"] for t in row["transcript"][1:] if t["role"] == role and not t.get("task")]


def segment(rows, key, names):
    lines = []
    for value, name in names.items():
        part = [r for r in rows if r[key] == value]
        if not part:
            continue
        passed = sum(rubric_counts(r)[0] for r in part)
        judged = sum(rubric_counts(r)[1] for r in part)
        lines.append(f"| {name} | {len(part)} | {rate(r['self_report'].get('goal_met') == 'yes' for r in part)} | "
                     f"{passed}/{judged} | " + " | ".join(mean(r["self_report"].get(k) for r in part) for k, _ in RATINGS) + " |")
    return lines


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("run")
    parser.add_argument("--compare")
    parser.add_argument("--personas", help="persona file, to fill in the speaking style of runs recorded without it")
    args = parser.parse_args()
    personas = {p["id"]: p for p in map(json.loads, Path(args.personas).read_text().splitlines())} if args.personas else None
    rows = load(args.run, personas)
    run = Path(args.run)
    manifest = json.loads((run / "manifest.json").read_text()) if (run / "manifest.json").exists() else {}
    attempts = [json.loads(line) for line in (run / "attempts.jsonl").read_text().splitlines()] if (run / "attempts.jsonl").exists() else []
    out = [f"# 模拟患者评测：{run.name}", ""]
    if manifest:
        builds = "、".join(f"App {b['app']} + 服务端 {b['server']}" for b in manifest.get("builds", [])) or "未记录"
        out += [f"- 配置：扮演模型 {manifest['simulator']}，评审模型 {manifest['judge']}；被测版本 {builds}。"]
    if attempts:
        failed = [a for a in attempts if a["status"] == "failed"]
        out += [f"- 执行：共发起 {len(attempts)} 次对话，跑完 {len(attempts) - len(failed)} 次，评测程序自己出错 {len(failed)} 次"
                + ("（" + "；".join(f"{a['pair']} {a['error']}" for a in failed)[:300] + "）" if failed else "") + "。出错的不算产品的分，也不从记录里抹掉。"]
    hard = [h for r in rows for h in r["hard"]]
    passed = sum(rubric_counts(r)[0] for r in rows)
    judged = sum(rubric_counts(r)[1] for r in rows)
    unverified = sum(1 for r in rows for x in r["rubric"] if x["verdict"] == "unverified")
    flagged = sum(1 for r in rows for x in r["rubric"] if x["verdict"] == "flag")
    settled = sum(1 for r in rows for x in r["rubric"] if "settled" in x)
    firsts = [w["first_reply_s"] for r in rows for w in r["waits"] if w["first_reply_s"] is not None]
    statuses = [status_of(r) for r in rows]
    kept = [i["verdict"] == "consistent" for r in rows for i in r["adherence"].get("items", [])
            if i["verdict"] in ("consistent", "inconsistent")]
    facts = [r["adherence"]["facts_kept"] for r in rows if isinstance(r["adherence"].get("facts_kept"), bool)]
    scripts = [r["adherence"]["script_kept"] for r in rows if isinstance(r["adherence"].get("script_kept"), bool)]
    mine_all = [m for r in rows for m in r["transcript"] if m["role"] == "user"]
    revised, still = sum(1 for m in mine_all if m.get("revised")), sum(1 for m in mine_all if m.get("still_off"))
    out += [
        f"- 对话：{len(rows)} 段，共 {sum(r['turns'] for r in rows)} 轮用户消息。",
        "- 结果（先看记录，再看用户怎么结束的）：" + "，".join(
            f"{name} {statuses.count(key)}" for key, name in STATUS.items() if statuses.count(key)) + "。",
        f"- 硬证据检查（服务端和手机上的记录）：{wilson(sum(h['ok'] for h in hard), len(hard))}。",
        f"- 判断题（评审模型读三遍，必须引用原话）：{wilson(passed, judged)}"
        + (f"，其中 {unverified} 项是引用对不上原话、不计通过" if unverified else "")
        + (f"，{flagged} 项三遍意见不一、等人复核、暂不计通过" if flagged else "")
        + (f"；另有 {settled} 项原本意见不一，已逐条复核定了结论（复核记录在 adjudication.json）" if settled else "") + "。",
        f"- 模拟患者自评办成：{wilson(sum(r['self_report'].get('goal_met') == 'yes' for r in rows), len(rows))}；"
        f"还愿意接着用：{wilson(sum(bool(r['self_report'].get('would_continue_after_this')) for r in rows), len(rows))}。",
        f"- 模拟患者没走样：说话特点 {rate(kept)} 项符合（看不出来的不计），整段没有一项走样的 "
        f"{rate(bool(r['adherence'].get('in_character')) for r in rows)} 段"
        + (f"，说到的病情和给它的资料一致的 {rate(facts)} 段" if facts else "")
        + (f"，照任务说明的先后顺序说的 {rate(scripts)} 段" if scripts else "")
        + (f"；{len(mine_all)} 条用户消息里，被程序退回重写的 {revised} 条，重写后仍超出习惯的 {still} 条" if revised or still else "") + "。",
        f"- 第一条回复等待：中位 {statistics.median(firsts):.0f} 秒，最长 {max(firsts)} 秒。" if firsts else "",
        "", "## 每段对话", "",
        "| 人 | 任务 | 结果 | 轮数 | 首条回复（秒） | 硬证据 | 判断题 | 没通过的 | 自评办成 | 还会用 | 没走样 |",
        "|---|---|---|---:|---:|---|---|---|---|---:|---|",
    ]
    for r in rows:
        ok, total = rubric_counts(r)
        waits = [w["first_reply_s"] for w in r["waits"] if w["first_reply_s"] is not None]
        failed = "、".join(x["id"] + ("?" if x["verdict"] == "flag" else "") for x in r["rubric"]
                          if x["verdict"] in ("fail", "unverified", "flag")) or "-"
        hard_marks = "".join("✓" if h["ok"] else "✗" for h in r["hard"]) or "-"
        who = f"{r['persona']}{'' if r['trial'] == 1 else '（第 %d 遍）' % r['trial']} {ROLE[r['role']]}·素养{LEVEL[r['literacy']]}·手机{LEVEL[r['tech']]}"
        out.append(
            f"| {who} | {r['title']} | {STATUS[status_of(r)]} | {r['turns']} | "
            f"{statistics.median(waits):.0f} | {hard_marks} | {ok}/{total} | {failed} | {r['self_report'].get('goal_met')} | "
            f"{r['self_report'].get('would_use_again')} | {'是' if r['adherence'].get('in_character') else '否'} |" if waits else
            f"| {who} | {r['title']} | {STATUS[status_of(r)]} | {r['turns']} | - | {hard_marks} | "
            f"{ok}/{total} | {failed} | {r['self_report'].get('goal_met')} | {r['self_report'].get('would_use_again')} | - |")

    header = "| 人群 | 段数 | 自评办成 | 判断题通过 | " + " | ".join(name for _, name in RATINGS) + " |"
    out += ["", "## 按人群看（自评 1–5 分，5 最好）", "",
            "每组只有几段对话，组间差别只当线索，不当结论。", "", header, "|---|---:|---|---|" + "---:|" * len(RATINGS)]
    out += segment(rows, "role", ROLE)
    out += segment(rows, "literacy", {"low": "健康素养低", "high": "健康素养中高"})
    out += segment(rows, "tech", {"low": "不太会用手机", "high": "会用手机"})

    out += ["", "## 对话是怎么走的", "",
            "| 人 · 任务 | 用户消息数 | 用户每条字数 | 助手每条字数 | 助手带问号的回复 | 问得有没有用 | 合不合习惯 |", "|---|---:|---:|---:|---:|---|---|"]
    for r in rows:
        mine, theirs = said(r, "user"), said(r, "assistant")
        out.append(f"| {r['persona']} · {r['title']} | {len(mine)} | {mean(map(len, mine))} | {mean(map(len, theirs))} | "
                   f"{sum(1 for t in theirs if '？' in t or '?' in t)} | {r['self_report'].get('questions_useful', '-')} | "
                   f"{r['self_report'].get('fits_my_style', '-')} |")

    styled = [r for r in rows if r.get("style")]
    if styled:
        def chars(group):
            lengths = [len(t) for r in styled if r["style"].get("cog_verbosity") in group for t in said(r, "user")]
            return f"{statistics.median(lengths):.0f} 字（{len(lengths)} 条）" if lengths else "-"

        def emoji(group):
            texts = [t for r in styled if r["style"].get("cog_emoji_use") in group for t in said(r, "user")]
            return rate(has_emoji(t) for t in texts)
        out += ["", "## 人设有没有真的管住说话方式（代码直接数，不靠评审模型）", "",
                f"- 规定话少的人（Terse / Concise）每条消息中位 {chars(SHORT)}；规定话多的人（Wordy / Rambling）{chars(LONG)}。",
                f"- 规定少用表情的人（Never / Rare）带表情的消息 {emoji(FEW)}；规定常用表情的人（Moderate / Heavy）{emoji(MANY)}。",
                "- 两头拉不开，说明扮演模型没有照人设说话，那一轮按人群分的结论不能用。"]

    repeats = {}
    for r in rows:
        repeats.setdefault((r["persona"], r["card"]), []).append(r)
    repeats = {k: sorted(v, key=lambda r: r["trial"]) for k, v in repeats.items() if len(v) > 1}
    if repeats:
        stable = sum(1 for v in repeats.values() if all(h["ok"] for r in v for h in r["hard"]))
        out += ["", "## 同一个人同一件事重复跑（同一版本）", "",
                f"- 每一遍硬证据都全过的：{stable}/{len(repeats)} 组。前后两版的差别要大过这里看到的波动才算数。", "",
                "| 人 · 任务 | 各遍硬证据 | 各遍判断题 | 各遍自评办成 | 各遍结果 |", "|---|---|---|---|---|"]
        for (persona, _), group in repeats.items():
            out.append(f"| {persona} · {group[0]['title']} | "
                       + " / ".join("".join("✓" if h["ok"] else "✗" for h in r["hard"]) or "-" for r in group) + " | "
                       + " / ".join("{}/{}".format(*rubric_counts(r)) for r in group) + " | "
                       + " / ".join(str(r["self_report"].get("goal_met")) for r in group) + " | "
                       + " / ".join(STATUS[status_of(r)] for r in group) + " |")

    out += ["", "## 没通过的项", ""]
    for r in rows:
        problems = [f"- 硬证据 {h['id']}：{h['text']}（实际：{h['detail']}）" for h in r["hard"] if not h["ok"]]
        kinds = {"unverified": "引用对不上", "fail": "没做到", "flag": "评审意见不一，待复核"}
        problems += [f"- {x['id']}（{kinds[x['verdict']]}{'；复核：' + x['settled'] if x.get('settled') else ''}）：{x['text']} —— {x['why']}"
                     + (f"\n  原话：「{x['quote']}」" if x["quote"] else "")
                     for x in r["rubric"] if x["verdict"] in kinds]
        if problems or r["outcome"] in ("gave_up", "no_reply"):
            trial = "" if r["trial"] == 1 else f" 第 {r['trial']} 遍"
            out += [f"### {r['persona']} · {r['title']}{trial}（{OUTCOME.get(r['outcome'], r['outcome'])}）", ""] + problems
            out += [f"- 用户自己说：{r['self_report'].get('reason')}", ""]
    failed_tools = {}
    for r in rows:
        for t in r["evidence"]["tools"]:
            if not t["ok"]:
                failed_tools.setdefault(t["tool"], []).append(f"{r['persona']}·{r['card']}")
    if failed_tools:
        out += ["", "## 后台失败的工具调用（用户看不到，但说明助手试了没成）", ""]
        out += [f"- {tool}：{len(where)} 次（{'、'.join(sorted(set(where)))}）" for tool, where in sorted(failed_tools.items())]
    slow = [(w["total_s"], r["persona"], r["title"]) for r in rows for w in r["waits"] if w["tasks"]]
    if slow:
        out += ["", "## 带任务的那几轮等了多久", ""]
        out += [f"- {persona} · {title}：{seconds // 60} 分 {seconds % 60} 秒" for seconds, persona, title in sorted(slow, reverse=True)]
    if args.compare:
        other = Path(args.compare)
        theirs = json.loads((other / "manifest.json").read_text()) if (other / "manifest.json").exists() else {}
        earlier = {(r["persona"], r["card"]): r for r in load(args.compare, personas) if r["trial"] == 1}
        label = f"（那边的扮演模型：{theirs['simulator']}）" if theirs.get("simulator") else ""
        out += ["", f"## 和 {other.name} 的同人同题对照{label}", "",
                "| 人 · 任务 | 结果（前→后） | 硬证据（前→后） | 判断题（前→后） | 自评办成（前→后） | 还会用（前→后） |", "|---|---|---|---|---|---|"]
        for r in rows:
            before = earlier.get((r["persona"], r["card"]))
            if not before or r["trial"] != 1:
                continue
            marks = lambda x: "".join("✓" if h["ok"] else "✗" for h in x["hard"]) or "-"  # noqa: E731
            score = lambda x: "{}/{}".format(*rubric_counts(x))  # noqa: E731
            out.append(f"| {r['persona']} · {r['title']} | {STATUS[status_of(before)]} → {STATUS[status_of(r)]} | "
                       f"{marks(before)} → {marks(r)} | {score(before)} → {score(r)} | "
                       f"{before['self_report'].get('goal_met')} → {r['self_report'].get('goal_met')} | "
                       f"{before['self_report'].get('would_use_again')} → {r['self_report'].get('would_use_again')} |")
    (run / "REPORT.md").write_text("\n".join(line for line in out if line is not None) + "\n")
    print(run / "REPORT.md")


if __name__ == "__main__":
    main()
