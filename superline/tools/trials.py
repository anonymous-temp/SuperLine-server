"""Trial tools (C3): `trial_prescreen`, `trial_match_start`, `trial_match_result`, plus the data the
给你看看 page (`trials_view`) and the star-map orbit (`orbit_trials`) need.

"""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from .. import bus, clock, db
from ..config import CONFIG
from ..integrations import base, matching, trials_v2 as v2
from ..integrations.trials_v2 import screening
from ..integrations import trials_catalogue as cat
from ..integrations.base import Unavailable

log = logging.getLogger("superline.trials")

from ..appapi import confirmations, cards as cards_mod
from ..appapi import inbox as inbox_mod
from ..appapi.store import get_card
from .registry import ToolError

NOTICE = cat.NOTICE
VERDICT_ZH = {"eligible": "可能符合", "ineligible": "不符合", "uncertain": "还说不准"}
VERDICT_SHORT = {"eligible": "符合", "ineligible": "不符合", "uncertain": "还说不准"}
CRIT_ZH = {
    "inclusion": {"pass": "符合", "blocks": "不符合", "unknown": "还说不准"},
    "exclusion": {"pass": "没碰到排除条件", "blocks": "碰到排除条件", "unknown": "还说不准"},
}
EFFECT_ORDER = {"blocks": 0, "unknown": 1, "pass": 2}
START_TIMEOUT = 3.0


def adapter():
    return base.get_matching()


# ---------------------------------------------------------------- confirm gate

# ---------------------------------------------------------------- helpers

def _short(s: str, n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _make_card(patient: str, type_: str, title: str, data: dict) -> str | None:
    try:
        return cards_mod.create(patient, type_, title, data)
    except Exception:                    # noqa: BLE001 - a missing card must not break the answer
        log.exception("card creation failed")
        return None


def _fit_item(r: dict) -> dict:
    t = r["trial"]
    why = [f"{c['text_zh']}（{c['evidence_zh']}）" if c["evidence_zh"] else c["text_zh"] for c in r["passed"]]
    unknown = r["needs"]
    item = {"trial_id": t["trial_id"], "title": t["title_zh"], "original_title": t["title"], "phase": t["phase"],
            "recruiting": t["status_zh"], "url": t["url"], "sites": t["sites"],
            "fit": "可能符合" if r["status"] == "eligible" else "还说不准",
            "why": why, "unknown": unknown, "overseas": t["access"] == "overseas"}
    if t["criteria_source"] == "title_only":
        item["note"] = "只看了题目和病种，完整的参加条件没拿到"
    return item


def _next_step(status: str) -> str:
    if status == "eligible":
        return f"想细看的话，点下面卡片上的同意，我把条件一条条对一遍。"
    return f"把这几项补上更好判断。也可以点下面卡片上的同意，我一条条对一遍。"


def _count_text(counts: dict) -> str:
    total, blocks, unknown = counts["total"], counts["blocks"], counts["unknown"]
    if blocks == unknown == 0:
        return f"{total} 条都没问题"
    text = f"{total} 条里 {blocks} 条不符合"
    return f"{text}，{unknown} 条还说不准" if unknown else text


def _legacy_record(tid):
    row = cat.get_legacy(tid)
    if row is None:
        return None
    return v2.normalize({
        "trial_id": tid, "title_zh": row["title_zh"], "title_en": row["title"] if tid.startswith("NCT") else None,
        "url": row["url"], "phase": row["phase"], "recruiting": row["status_zh"],
        "relevance_tier": "B", "sources": ["legacy_catalogue"],
    })


def _card_for(patient, tid, *, store=None, match=None, history=None):
    store = v2.catalogue() if store is None else store
    row = store.get(tid) or _legacy_record(tid)
    if row is None:
        return None
    card = v2.make_card(row, store=store, patient=patient, match=match)
    if history:
        card["match_history"] = history
    card["next_step"] = _card_next_step(card)
    return card


def _current(job, *, row=None, trial=None, facts_version=None):
    if job is None:
        return False
    tid = job["trial_id"]
    trial = cat.get(tid) if trial is None else trial
    row = v2.catalogue().get(tid) if row is None or "legacy_catalogue" in row["sources"] else row
    facts_version = matching.review_facts_version(job["patient"]) if facts_version is None else facts_version
    return matching.review_is_current(job, facts_version, matching.review_criteria_version(trial, row))


def _finished_at(job):
    return job.get("finished_at") or (job.get("result") or {}).get("finished_at")


def _card_next_step(card):
    if not v2.view.recruiting_now(card.get("recruiting")):
        return "现在不能报名，可以先看看其他试验。"
    match = card.get("match") or {}
    if match.get("status") != "done":
        return _next_step("eligible" if card["fit_status"] == "possible" else "uncertain")
    step = {"eligible": "可以找研究团队问问怎么参加。",
            "ineligible": "有几条不符合，可以问问研究医生有没有例外。"}.get(
                match["verdict"], "把还缺的检查结果给研究医生看，让医生定。")
    count = match.get("count_text")
    return (f"{count}。" if count else "") + step


def _run_summary(j: dict, with_criteria: bool = True, max_criteria: int | None = None, *, for_page=False,
                 historical=False) -> dict:
    t = cat.get(j["trial_id"]) or {}
    out = {"job_id": j["job_id"], "trial_id": j["trial_id"], "title": t.get("title_zh", j["trial_id"]), "status": j["status"],
           "started_at": j["started_at"], "notice": NOTICE}
    out.update(facts_version=j.get("facts_version"), criteria_version=j.get("criteria_version"))
    if historical:
        out["historical"] = True
    res = matching.public_result(j)
    if j["status"] in ("queued", "running"):
        out["progress"] = "排着队" if j["status"] == "queued" else "正在一条条核对"
        out["label"] = "正在一条条核对"
    elif j["status"] == "failed":
        err = res.get("error") or {}
        out["label"] = "这次没核对完"
        out["error"] = {"message": matching.failure_message(err.get("code"))}
        out["finished_at"] = res.get("finished_at")
    else:
        out["verdict"] = res.get("verdict")
        verdict = res.get("verdict")
        row = v2.catalogue().get(j["trial_id"])
        recruiting = v2.view.recruiting_label(row["recruiting"] if row else t.get("status_zh"))
        label = VERDICT_ZH.get(verdict, "")
        if verdict == "eligible" and not v2.view.recruiting_now(recruiting):
            label = recruiting or "还不知道招不招人"
        out["verdict_zh"] = label
        counts = res["counts"]
        out["counts"] = counts
        unknown = counts["unknown"]
        if verdict in ("eligible", "ineligible"):
            out["label"] = label
        else:
            out["label"] = f"还有 {unknown} 条说不准" if unknown else "还说不准"
        if counts["total"]:
            out["count_text"] = _count_text(counts)
        out["finished_at"] = _finished_at(j)
        crit = res.get("criteria") or []
        questions = [q.get("fact") if isinstance(q, dict) else q for q in res.get("open_questions") or []]
        questions = [q.strip() for q in questions if isinstance(q, str) and q.strip()]
        if for_page:
            out["blocks"] = [{"label": CRIT_ZH[c["kind"]]["blocks"],
                              "reason": c.get("evidence") or c["text"]}
                             for c in crit if c["effect"] == "blocks"]
            questions.extend(c["needs"] for c in crit if c["effect"] == "unknown" and isinstance(c.get("needs"), str))
        out["open_questions"] = list(dict.fromkeys(q.strip() for q in questions if q.strip()))
        if with_criteria:
            crit = sorted(crit, key=lambda c: EFFECT_ORDER[c["effect"]])
            out["criteria"] = [
                {"text": c["text"], "kind": "入选" if c["kind"] == "inclusion" else "排除",
                 **({"effect": c["effect"]} if for_page else {}),
                 "verdict": CRIT_ZH[c["kind"]][c["effect"]],
                 "reason": c.get("evidence") or "",
                 **({"needs": str(c["needs"])} if c.get("needs") and c["effect"] == "unknown" else {})}
                for c in crit[:max_criteria]]
            omitted = len(crit) - len(out["criteria"])
            if omitted:
                out["criteria_omitted"] = omitted
    return out


def _match_say(title: str, result: dict, label: str) -> str:
    counts = result["counts"]
    parts = [f"《{_short(title, 65)}》对完了：{label}。"]
    if counts["blocks"]:
        blockers = [c for c in result["criteria"] if c["effect"] == "blocks"]
        inclusion = sum(c["kind"] == "inclusion" for c in blockers)
        exclusion = len(blockers) - inclusion
        groups = []
        if inclusion:
            groups.append(f"{inclusion} 条参加条件不符合")
        if exclusion:
            groups.append(f"{exclusion} 条碰到排除条件")
        reasons = [_short(c["evidence"] or c["text"], 48).rstrip("。；") for c in blockers[:2]]
        parts.append(f"主要是 {'、'.join(groups)}：{'；'.join(reasons)}。")
    if counts["unknown"]:
        parts.append(f"还有 {counts['unknown']} 条说不准。")
    if counts["pass"] and not counts["blocks"] and not counts["unknown"]:
        parts.append(f"{_count_text(counts)}。")
    return "".join(parts)


# ---------------------------------------------------------------- handlers

def prescreen_fits(patient: str) -> tuple[set, dict, list]:
    """(conditions, trials_view result, recruiting trials not ruled out) from the stored per-patient screening."""
    conditions = cat.patient_conditions(patient)
    res = trials_view(patient, with_match=False, conditions=conditions)
    fits = [card for card in res["trials"] if card["fit_status"] != "ineligible"
            and v2.view.recruiting_now(card.get("recruiting"))]
    return conditions, res, fits


async def trial_prescreen(ctx, args: dict) -> dict:
    # Explicit pages instead of a silent cap: `cursor` is an offset into the screening order, `next_cursor` is null on
    # the last page.
    limit = max(1, min(10, int(args.get("limit") or 5)))
    offset = max(0, int(args.get("cursor") or 0))
    conditions, res, fits = prescreen_fits(ctx.patient)
    shown = fits[offset:offset + limit]
    data = {"trials": [v2.summary(card) for card in shown], "counts": res["counts"], "total_trials": len(res["trials"]),
            "matching_total": len(fits), "next_cursor": offset + limit if offset + limit < len(fits) else None,
            "notice": NOTICE}
    if not conditions:
        data["reason"] = "condition_required"
        say = "你想查哪一种病的临床试验？告诉我你的病情，我再按记录初筛。"
    elif not res["trials"]:
        data.update(reason="no_catalogue_trials", registry_search_url="https://clinicaltrials.gov/search")
        say = "本地目录里没有与你记录的病情相符的试验。你可以到 ClinicalTrials.gov 按病名继续查找。"
    elif fits:
        say = f"按现在的资料粗看，有 {len(fits)} 个试验你可能合适，或者还说不准。"
    else:
        say = "本地目录里暂时没有与你的情况相符、且正在招人的试验。"
    out = {"data": data, "say": say, "as_of": clock.real.iso()}
    if shown and (card := _make_card(ctx.patient, "push.trial", shown[0]["title"], shown[0])):
        out["card"] = card
    return out


async def trial_match_start(ctx, args: dict) -> dict:
    trial_id = str(args.get("trial_id") or "").strip()
    catalogue = v2.catalogue()
    trial = cat.get(trial_id, catalogue=catalogue)
    if trial is None:
        raise ToolError("not_found", "没有找到这个试验")
    trial_id = trial["trial_id"]
    ad = adapter()
    store = _store(ad)
    force = args.get("force") is True
    if store is not None and not force:
        current = store.completed_review(ctx.patient, trial_id, matching.review_facts_version(ctx.patient),
                                         matching.review_criteria_version(trial, catalogue.get(trial_id)))
        if current:
            match = _run_summary(current, max_criteria=None, for_page=True)
            result = _card_for(ctx.patient, trial_id, store=catalogue, match=match)
            card = cards_mod.create(ctx.patient, "push.trial", result["title"], result)
            data = {**_run_summary(current, with_criteria=False), "status": "already_current",
                    "already": True, "historical": False}
            return {"data": data, "card": card,
                    "say": _match_say(trial["title_zh"], matching.public_result(current), match["verdict_zh"]),
                    "as_of": clock.real.iso()}
    if "confirm_token" not in args:
        summary = cat.consent_summary(trial_id, store, trial=trial)
        data = {"status": "awaiting_confirmation", "trial_id": trial_id, "already": False, "historical": False}
        if force:
            data["force"] = summary["force"] = True
        card = cards_mod.create(ctx.patient, "confirm.trial", summary["title"], summary)
        return {"data": data, "card": card, "cards": [card], "say": "要不要一条条核对，点下面卡片选一下。"}
    minutes = cat.match_duration(trial, store)
    title = trial["title_zh"]
    if store is not None and not force:
        for j in store.for_patient(ctx.patient, trial_id, latest_only=True):
            if not _current(j, trial=trial):
                continue
            if j["status"] in ("queued", "running"):
                confirmations.consume(ctx.patient, "trial", trial_id, args["confirm_token"])
                return {"data": {**_run_summary(j), "already": True, "historical": False, "duration_min_est": minutes},
                        "say": f"《{title}》已经在核对了，不用重新开始。",
                        "as_of": clock.real.iso()}
    summary = cat.patient_summary(ctx.patient)
    today = clock.real.today()
    with db.tx() as conn:
        confirmations.consume(ctx.patient, "trial", trial_id, args["confirm_token"], conn=conn)
        usage = conn.execute("SELECT count FROM trial_start_limits WHERE patient=? AND day=?",
                             (ctx.patient, today.isoformat())).fetchone()
        if (usage[0] if usage else 0) >= CONFIG.trial_daily_limit:
            raise ToolError("daily_trial_limit", f"今天的试验核对次数已用完（每天最多 {CONFIG.trial_daily_limit} 次），明天可以再试。")
        conn.execute("DELETE FROM trial_start_limits WHERE day<?", ((today - timedelta(days=1)).isoformat(),))
        conn.execute("""INSERT INTO trial_start_limits(patient,day,count) VALUES (?,?,1)
                        ON CONFLICT(patient,day) DO UPDATE SET count=count+1""", (ctx.patient, today.isoformat()))
    try:
        async with asyncio.timeout(START_TIMEOUT):
            r = await ad.start(summary, trial, patient=ctx.patient)
    except TimeoutError:
        log.warning("timed out waiting for trial submission")
        raise ToolError("unavailable", "已经发出去了，还没收到回音，过一会儿再问我进度。",
                        stage="unknown", trial_id=trial_id) from None
    except Unavailable:
        log.warning("trial matching service unavailable")
        raise ToolError("unavailable", matching.failure_message("unavailable"), retry=True,
                        stage="unavailable", trial_id=trial_id) from None
    pos = r.get("queue_position", 0)
    data = {"job_id": r["job_id"], "trial_id": trial_id, "title": title, "status": r["status"],
            "queue_position": pos, "eta_min": [minutes, minutes], "duration_min_est": minutes, "notice": NOTICE,
            "already": False, "historical": False}
    progress = "正在一条条核对" if r["status"] == "running" else f"排上了，开始后大约 {minutes} 分钟出结果"
    say = f"《{title}》{progress}。"
    return {"data": data, "say": say, "as_of": clock.real.iso()}


def _historical_say(job, title):
    if job["status"] == "done":
        finished = _finished_at(job)
        when = f"{finished[:10]} 核对过一次（用的旧资料）" if finished else "以前核对过一次（日期不详）"
        return f"《{_short(title, 60)}》{when}。现在以新资料粗看的结果为准。要重新核对，得你点同意。"
    return f"{job['started_at'][:10]} 那次核对用的是旧资料，要按新资料再对一遍，得你点同意。"


def refresh_start_replay(patient, result):
    data = result.get("data", {})
    job_id = data.get("job_id")
    if data.get("status") == "awaiting_confirmation":
        card = get_card(patient, result["card"]) if result.get("card") else None
        if card and card["data"].get("status") == "declined":
            return {key: value for key, value in result.items() if key not in {"card", "cards"}} | {
                "data": {**data, "status": "declined", "already": True}, "say": "好，那先不核对了。"}
        return {**result, "data": {**data, "already": True},
                "say": "卡片已经在下面了，点同意才开始。"}
    store = _store(adapter()) if job_id else None
    job = store.get(job_id) if store else None
    if data.get("status") == "already_current" and job and job["patient"] == patient and _current(job):
        return result
    if not job or job["patient"] != patient or job["status"] == "failed" or _current(job):
        return {**result, "data": {**data, "already": True},
                "say": "这个已经在核对了。"} if job_id else result
    run = {**_run_summary(job, historical=True, with_criteria=False), "already": True}
    return {**result, "data": run, "say": _historical_say(job, run["title"])}


async def trial_match_result(ctx, args: dict) -> dict:
    trial_id = args.get("trial_id") or None
    catalogue = v2.catalogue()
    if trial_id:
        trial = cat.get(trial_id, catalogue=catalogue)
        if trial is None:
            raise ToolError("not_found", "没有找到这个试验")
        trial_id = trial["trial_id"]
    store = _store(adapter())
    jobs = store.for_patient(ctx.patient, trial_id, latest_only=True) if store is not None else []
    facts_version = matching.review_facts_version(ctx.patient) if jobs else None
    stale = [job["status"] in ("done", "queued", "running") and not _current(job, facts_version=facts_version)
             for job in jobs]
    # One run per trial (latest_only); the two newest carry their criteria, older ones their verdict and counts.
    runs = [_run_summary(j, with_criteria=(i < 2), historical=stale[i]) for i, j in enumerate(jobs)]
    data = {"runs": runs, "notice": NOTICE}
    out = {"data": data, "as_of": clock.real.iso()}
    if trial_id:
        match = (_run_summary(jobs[0], max_criteria=None, for_page=True, historical=stale[0]) if jobs else None)
        history = [match] if match and match.get("historical") and match["status"] == "done" else None
        trial = _card_for(ctx.patient, trial_id, store=catalogue,
                          match=match if match and not match.get("historical") else None, history=history)
        if trial is None:
            raise ToolError("not_found", "没有找到这个试验")
        card = _make_card(ctx.patient, "push.trial", trial["title"], trial)
        if card:
            out["card"] = card
        data["trial"] = v2.summary(trial)
        if not runs:
            data["trial"] = trial
    for run in runs:
        if trial := _card_for(ctx.patient, run["trial_id"], store=catalogue):
            run.update({key: trial[key] for key in ("registry", "title_zh", "title_en", "fit_status", "assessment_status", "plain")})
    if not runs:
        out["say"] = trial["plain"] + "还没一条条核对过。" if trial_id else "还没一条条核对过，可以先看粗看的结果。"
        return out

    head = runs[0]
    if head.get("historical"):
        say = _historical_say(jobs[0], head["title"])
    elif head["status"] in ("queued", "running"):
        minutes = cat.match_duration(cat.get(head["trial_id"], catalogue=catalogue) or {}, store)
        head["duration_min_est"] = minutes
        say = f"《{head['title']}》排上了，开始后大约 {minutes} 分钟出结果，好了告诉你。"
    elif head["status"] == "failed":
        say = f"《{head['title']}》{head['error']['message']}"
    else:
        say = _match_say(head["title"], matching.public_result(jobs[0]), head["verdict_zh"])
    out.update(data=data, say=say)
    return out


def _store(ad):
    svc = getattr(ad, "service", None)
    return getattr(svc, "store", None)


async def after_patient_reset(job_ids: set[str]) -> None:
    service = getattr(adapter(), "service", None)
    if service is not None:
        await service.after_patient_reset(job_ids)


# ---------------------------------------------------------------- completion: inbox, card, event

def notify_done(job: dict) -> None:
    """Hook called by the match service when a job ends (done or failed)."""
    patient, tid = job["patient"], job["trial_id"]
    t = cat.get(tid) or {"title_zh": tid}
    title = t["title_zh"]
    res = matching.public_result(job)
    if job["status"] == "done" and not _current(job):
        finished = _finished_at(job)
        when = f"{finished[:10]} 的" if finished else "早先的"
        history = [_run_summary(job, max_criteria=None, for_page=True, historical=True)]
        trial = _card_for(patient, tid, history=history)
        card = _make_card(patient, "push.trial", title, trial) if trial else None
        _post(patient, f"《{_short(title, 64)}》有一次{when}旧核对，资料已经更新了，以新的为准。",
              "资料已更新。用 trial_match_result 查看注明日期的历史结果，当前结论以初筛为准。", card)
    elif job["status"] == "done":
        verdict = res.get("verdict", "uncertain")
        counts = res["counts"]
        count_text = _count_text(counts) if counts["total"] else ""
        match = _run_summary(job, max_criteria=None, for_page=True)
        trial = _card_for(patient, tid, match=match)
        card = _make_card(patient, "push.trial", title, trial) if trial else None
        finished = _finished_at(job)
        when = f"{finished[:10]} " if finished else ""
        summary = f"{when}核对完了：{match['verdict_zh']}。"
        if count_text:
            summary += f"{count_text}。"
        speak = f"“{_short(title, 116 - len(summary))}”{summary}"
        hint = _short("核对完了。先用 trial_match_result 现查，说结论、主要挡住的条件，还有缺什么。"
                      "只有问能不能参加时才补一句由研究医生定，不要保证能参加。", 590)
        _post(patient, speak, hint, card)
        bus.publish({"kind": "trial.match_result", "source": "system", "actor": {"type": "trial", "id": tid},
                     "target": {"type": "patient", "id": patient}, "data": {"trial_id": tid, "verdict": verdict},
                     "text": f"{patient} 的试验 {tid} 逐条核对完成：{VERDICT_SHORT[verdict]}"})
    else:
        reason = matching.failure_message((res.get("error") or {}).get("code"))
        speak = f"《{title}》{reason}"
        hint = "试验逐条核对失败。用 trial_match_result 看一眼状态，用“你”直接说明核对没完成，无需归责，再问是否愿意重试；不要编造结果。"
        _post(patient, speak, hint, None)


def _post(patient: str, speak: str, hint: str, card: str | None) -> None:
    inbox_mod.post(patient, "trial", speak, hint, card=card, priority="normal")


# ---------------------------------------------------------------- views

def _latest_runs(patient: str) -> dict[str, dict]:
    store = _store(adapter())
    return {j["trial_id"]: j for j in store.for_patient(patient, latest_only=True)} if store is not None else {}


def trials_view(patient: str, *, with_match=True, conditions=None) -> dict:
    """Return uncapped trial v2 cards in patient screening order."""
    store = v2.catalogue()
    jobs = _store(adapter()) if with_match else None
    runs = {}
    if jobs is not None:
        for job in jobs.for_patient(patient):
            runs.setdefault(job["trial_id"], []).append(job)
    version = matching.review_facts_version(patient) if runs else None
    facts_hash = screening.digest(screening.facts_for(patient))
    items = []
    rows = store.rows()
    if not rows:
        rows = [_legacy_record(t["trial_id"]) for t in cat.all_trials()]
    seen = {row["trial_id"] for row in rows}
    rows.extend(row for tid in runs.keys() - seen if (row := _legacy_record(tid)) is not None)
    for row in rows:
        if conditions is not None and not cat.matches_conditions(row, conditions):
            continue
        attempts = runs.get(row["trial_id"], [])
        if row["relevance_tier"] == "C" and not attempts:
            continue
        history, match = [], None
        for index, job in enumerate(attempts):
            current = _current(job, row=row, facts_version=version)
            if index == 0 and (current or job["status"] == "failed"):
                match = _run_summary(job, max_criteria=None, for_page=True)
            elif job["status"] == "done":
                history.append(_run_summary(job, max_criteria=None, for_page=True, historical=True))
        card = v2.make_card(row, store=store, patient=patient, facts_hash=facts_hash, match=match)
        if history:
            card["match_history"] = history
        card["next_step"] = _card_next_step(card)
        items.append(card)
    items.sort(key=v2.sort_key)
    return {"patient": patient, "trials": items,
            "counts": {status: sum(card["fit_status"] == status for card in items) for status in ("possible", "unknown", "ineligible")},
            "notice": f"{NOTICE}。", "as_of": clock.real.iso()}


def refresh_stored_review(patient, data):
    data = matching.review_display_value(data)
    match = data.get("match") or {}
    job_id = match.get("job_id")
    if not job_id or match.get("status") != "done":
        return data
    store = _store(adapter())
    job = store.get(job_id) if store else None
    if job is None or job["patient"] != patient:
        return data
    if _current(job):
        match = _run_summary(job, max_criteria=None, for_page=True)
        refreshed = _card_for(patient, job["trial_id"], match=match)
        return {**data, **refreshed} if refreshed else data
    history = [_run_summary(job, max_criteria=None, for_page=True, historical=True)]
    return _card_for(patient, job["trial_id"], history=history) or data


def _condition_codes(patient, disease):
    from ..wm import recorded_disease_id, specs

    disease = disease or recorded_disease_id(patient)
    codes = specs.get(disease).raw.get("trial_conditions", ()) if disease else ()
    # A spec without its own trial codes uses the person's recorded condition, as the patient pages do.
    return codes or tuple(cat.patient_conditions(patient) or ())


def orbit_trials(patient: str, limit: int = 8, *, disease=None) -> list[dict]:
    """Orbit-view segment entries for the star map: `category` is always `trial`."""
    res = cat.prescreen_patient(patient, conditions=_condition_codes(patient, disease))
    runs = _latest_runs(patient)
    out, extra = [], 0
    version = matching.review_facts_version(patient) if runs else None
    for r in res["trials"]:
        j = runs.get(r["trial_id"])
        if j and j["status"] == "done" and not _current(j, facts_version=version):
            j = None
        if (r["status"] == "ineligible" and j is None) or (extra >= limit and j is None):
            continue
        extra += 0 if j else 1
        state = (j["status"] if j else r["status"])
        if j and j["status"] == "done":
            state = "match_" + ((j.get("result") or {}).get("verdict") or "uncertain")
        out.append({"category": "trial", "trial_id": r["trial_id"], "label": r["trial"]["title_zh"], "status": state,
                    "fit": r["status"], "match_job": j["job_id"] if j else None})
    return out


def patient_card_trials(patient: str, *, disease=None) -> dict:
    """`trials` part of GET /api/v1/patients/{id} (operator person card)."""
    res = cat.prescreen_patient(patient, conditions=_condition_codes(patient, disease))
    runs = _latest_runs(patient)
    version = matching.review_facts_version(patient) if runs else None
    matches = []
    for tid, job in runs.items():
        historical = job["status"] == "done" and not _current(job, facts_version=version)
        matches.append({"trial_id": tid, "status": job["status"], "verdict": (job.get("result") or {}).get("verdict"),
                        "job_id": job["job_id"], "historical": historical, "finished_at": job.get("finished_at")})
    return {"counts": res["counts"], "matches": matches}


# ---------------------------------------------------------------- registration and startup

HANDLERS = {"trial_prescreen": trial_prescreen, "trial_match_start": trial_match_start, "trial_match_result": trial_match_result}
_hooked = False


def install_hooks() -> None:
    global _hooked
    if not _hooked:
        matching.DONE_HOOKS.append(notify_done)
        _hooked = True


async def startup() -> None:
    """Resume unfinished matches after a restart (registered with `superline.app.register_startup`)."""
    install_hooks()
    ad = adapter()
    fn = getattr(ad, "resume", None)
    if fn:
        n = await fn()
        if n:
            log.info("resumed %s unfinished trial match job(s)", n)
