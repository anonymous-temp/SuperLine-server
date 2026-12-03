"""Turn a run directory of `sim.py` into REPORT.md (Chinese, for the product owner).

    python3 -P report.py runs/round1 [--compare runs/earlier]

With --compare, conversations with the same persona and card in both runs are laid side by side: this is the paired
before/after reading used to tune the product (same person, same task, different app or server version).
"""
import argparse
import json
import statistics
from pathlib import Path

ROLE = {"patient": "本人", "carer": "家属"}
LEVEL = {"low": "低", "high": "中高"}
OUTCOME = {"done": "办成", "partly": "办成一部分", "gave_up": "不想用了", "no_reply": "没等到回复", "turn_limit": "到轮数上限"}
RATINGS = [("understood_me", "懂我"), ("easy_to_follow", "好懂"), ("little_effort", "省事"), ("trust", "信任"),
           ("would_use_again", "还会用")]


def load(run):
    rows = [json.loads(p.read_text()) for p in sorted(Path(run).glob("p*-*.json"))]
    return [r for r in rows if "rubric" in r]


def rubric_counts(row):
    judged = [r for r in row["rubric"] if r["verdict"] != "na"]
    return sum(1 for r in judged if r["verdict"] == "pass"), len(judged)


def mean(values):
    values = [v for v in values if isinstance(v, (int, float))]
    return f"{statistics.mean(values):.1f}" if values else "-"


def rate(flags):
    flags = list(flags)
    return f"{sum(flags)}/{len(flags)}" if flags else "-"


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
    args = parser.parse_args()
    rows = load(args.run)
    out = [f"# 模拟患者评测：{Path(args.run).name}", ""]
    hard = [h for r in rows for h in r["hard"]]
    passed = sum(rubric_counts(r)[0] for r in rows)
    judged = sum(rubric_counts(r)[1] for r in rows)
    unverified = sum(1 for r in rows for x in r["rubric"] if x["verdict"] == "unverified")
    firsts = [w["first_reply_s"] for r in rows for w in r["waits"] if w["first_reply_s"] is not None]
    out += [
        f"- 对话：{len(rows)} 段，共 {sum(r['turns'] for r in rows)} 轮用户消息。",
        f"- 硬证据检查（服务端和手机上的记录）：{sum(h['ok'] for h in hard)}/{len(hard)} 项通过。",
        f"- 判断题（评审模型逐条判，必须引用原话）：{passed}/{judged} 项通过"
        + (f"，另有 {unverified} 项引用对不上原话、不计通过" if unverified else "") + "。",
        f"- 模拟患者自评：{rate(r['self_report'].get('goal_met') == 'yes' for r in rows)} 段认为事情办成了，"
        f"{rate(bool(r['self_report'].get('would_continue_after_this')) for r in rows)} 段表示还愿意接着用。",
        "- 模拟患者按人设说话：逐项特点 {} 项符合（看不出来的不计）；整段没有任何一项走样的 {} 段。".format(
            rate(i["verdict"] == "consistent" for r in rows for i in r["adherence"].get("items", [])
                 if i["verdict"] in ("consistent", "inconsistent")),
            rate(bool(r["adherence"].get("in_character")) for r in rows)),
        f"- 第一条回复等待：中位 {statistics.median(firsts):.0f} 秒，最长 {max(firsts)} 秒。" if firsts else "",
        "", "## 每段对话", "",
        "| 人 | 任务 | 结果 | 轮数 | 首条回复（秒） | 硬证据 | 判断题 | 没通过的 | 自评办成 | 还会用 | 没走样 |",
        "|---|---|---|---:|---:|---|---|---|---|---:|---|",
    ]
    for r in rows:
        ok, total = rubric_counts(r)
        waits = [w["first_reply_s"] for w in r["waits"] if w["first_reply_s"] is not None]
        failed = "、".join(x["id"] for x in r["rubric"] if x["verdict"] in ("fail", "unverified")) or "-"
        hard_marks = "".join("✓" if h["ok"] else "✗" for h in r["hard"]) or "-"
        out.append(
            f"| {r['persona']} {ROLE[r['role']]}·素养{LEVEL[r['literacy']]}·手机{LEVEL[r['tech']]} | {r['title']} | "
            f"{OUTCOME.get(r['outcome'], r['outcome'])} | {r['turns']} | {statistics.median(waits):.0f} | {hard_marks} | "
            f"{ok}/{total} | {failed} | {r['self_report'].get('goal_met')} | {r['self_report'].get('would_use_again')} | "
            f"{'是' if r['adherence'].get('in_character') else '否'} |" if waits else
            f"| {r['persona']} | {r['title']} | {OUTCOME.get(r['outcome'], r['outcome'])} | {r['turns']} | - | {hard_marks} | "
            f"{ok}/{total} | {failed} | {r['self_report'].get('goal_met')} | {r['self_report'].get('would_use_again')} | - |")
    header = "| 人群 | 段数 | 自评办成 | 判断题通过 | " + " | ".join(name for _, name in RATINGS) + " |"
    out += ["", "## 按人群看（自评 1–5 分，5 最好）", "", header, "|---|---:|---|---|" + "---:|" * len(RATINGS)]
    out += segment(rows, "role", ROLE)
    out += segment(rows, "literacy", {"low": "健康素养低", "high": "健康素养中高"})
    out += segment(rows, "tech", {"low": "不太会用手机", "high": "会用手机"})
    out += ["", "## 没通过的项", ""]
    for r in rows:
        problems = [f"- 硬证据 {h['id']}：{h['text']}（实际：{h['detail']}）" for h in r["hard"] if not h["ok"]]
        problems += [f"- {x['id']}（{'引用对不上' if x['verdict'] == 'unverified' else '没做到'}）：{x['text']} —— {x['why']}"
                     + (f"\n  原话：「{x['quote']}」" if x["quote"] else "")
                     for x in r["rubric"] if x["verdict"] in ("fail", "unverified")]
        if problems or r["outcome"] in ("gave_up", "no_reply"):
            out += [f"### {r['persona']} · {r['title']}（{OUTCOME.get(r['outcome'], r['outcome'])}）", ""] + problems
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
        earlier = {(r["persona"], r["card"]): r for r in load(args.compare)}
        out += ["", f"## 和 {Path(args.compare).name} 的同人同题对照", "",
                "| 人 · 任务 | 硬证据（前→后） | 判断题（前→后） | 自评办成（前→后） | 还会用（前→后） |", "|---|---|---|---|---|"]
        for r in rows:
            before = earlier.get((r["persona"], r["card"]))
            if not before:
                continue
            marks = lambda x: "".join("✓" if h["ok"] else "✗" for h in x["hard"]) or "-"  # noqa: E731
            score = lambda x: "{}/{}".format(*rubric_counts(x))  # noqa: E731
            out.append(f"| {r['persona']} · {r['title']} | {marks(before)} → {marks(r)} | {score(before)} → {score(r)} | "
                       f"{before['self_report'].get('goal_met')} → {r['self_report'].get('goal_met')} | "
                       f"{before['self_report'].get('would_use_again')} → {r['self_report'].get('would_use_again')} |")
    Path(args.run, "REPORT.md").write_text("\n".join(line for line in out if line is not None) + "\n")
    print(Path(args.run, "REPORT.md"))


if __name__ == "__main__":
    main()
