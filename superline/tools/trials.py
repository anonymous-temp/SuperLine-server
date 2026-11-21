"""Trial tools (C3): `trial_prescreen`, `trial_match_start`, `trial_match_result`, plus the data the
给你看看 page (`trials_view`) and the star-map orbit (`orbit_trials`) need.

"""
from __future__ import annotations

import asyncio
import json
import logging

from .. import bus, clock, ids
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
VERDICT_ZH = {"eligible": "看起来符合", "ineligible": "看起来不符合", "uncertain": "还不能确定"}
VERDICT_SHORT = {"eligible": "符合", "ineligible": "不符合", "uncertain": "不确定"}
CRIT_ZH = {
    "inclusion": {"pass": "符合", "blocks": "不符合", "unknown": "待确认"},
    "exclusion": {"pass": "未发现排除情况", "blocks": "有排除情况", "unknown": "待确认"},
}
EFFECT_ORDER = {"blocks": 0, "unknown": 1, "pass": 2}
MAX_BODY = 3000          # characters of JSON a result may carry (the transport truncates at 3,500)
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
    why = [f"{c['text_zh']}（{c['evidence_zh']}）" if c["evidence_zh"] else c["text_zh"] for c in r["passed"]][:3]
    unknown = r["needs"][:3]
    item = {"trial_id": t["trial_id"], "title": t["title_zh"], "original_title": _short(t["title"], 90), "phase": t["phase"],
            "recruiting": t["status_zh"], "url": t["url"], "sites": _short(t["sites"], 90),
            "fit": "可能符合" if r["status"] == "eligible" else "还不确定",
            "why": why, "unknown": unknown, "overseas": t["access"] == "overseas"}
    if t["criteria_source"] == "title_only":
        item["note"] = "只依据标题和病种初筛，完整入选标准没有取到"
    return item


def _next_step(status: str) -> str:
    if status == "eligible":
        return f"您可以在确认卡上同意逐条核对。{NOTICE}。"
    return f"补上这些信息后更好判断。您也可以在确认卡上同意逐条核对。{NOTICE}。"


def _count_text(counts: dict) -> str:
    total, blocks, unknown = counts["total"], counts["blocks"], counts["unknown"]
    if blocks == unknown == 0:
        return f"{total} 条都没发现问题"
    text = f"{total} 条里 {blocks} 条不符合"
    return f"{text}、{unknown} 条待确认" if unknown else text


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
    match = card.get("match") or {}
    if match.get("status") != "done":
        return _next_step("eligible" if card["fit_status"] == "possible" else "uncertain")
    step = {"eligible": "可以联系研究团队了解入组流程。",
            "ineligible": "目前有不符合的条目，可以问问研究医生是否有例外。"}.get(
                match["verdict"], "把还缺的检查结果告诉研究医生，由医生判断。")
    count = match.get("count_text")
    return (f"{count}。" if count else "") + step + NOTICE + "。"


def _run_summary(j: dict, with_criteria: bool = True, max_criteria: int | None = 10, *, for_page=False,
                 historical=False) -> dict:
    t = cat.get(j["trial_id"]) or {}
    out = {"job_id": j["job_id"], "trial_id": j["trial_id"], "title": t.get("title_zh", j["trial_id"]), "status": j["status"],
           "started_at": j["started_at"], "notice": NOTICE}
    out.update(facts_version=j.get("facts_version"), criteria_version=j.get("criteria_version"))
    if historical:
        out["historical"] = True
    res = matching.public_result(j)
    if j["status"] in ("queued", "running"):
        out["progress"] = "排队中" if j["status"] == "queued" else "平台正在逐条核对"
        out["label"] = "正在逐条核对"
    elif j["status"] == "failed":
        err = res.get("error") or {}
        out["label"] = "核对未完成"
        out["error"] = {"message": matching.failure_message(err.get("code"))}
        out["finished_at"] = res.get("finished_at")
    else:
        out["verdict"] = res.get("verdict")
        out["verdict_zh"] = VERDICT_ZH.get(res.get("verdict"), "")
        counts = res["counts"]
        out["counts"] = counts
        unknown = counts["unknown"]
        verdict = res.get("verdict")
        if verdict in ("eligible", "ineligible"):
            out["label"] = VERDICT_SHORT[verdict]
        else:
            out["label"] = f"还有 {unknown} 条待确认" if unknown else "还需确认"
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
        else:
            out["open_questions"] = [_short(q, 40) for q in questions][:6]
        if with_criteria:
            crit = sorted(crit, key=lambda c: EFFECT_ORDER[c["effect"]])
            out["criteria"] = [
                {"text": c["text"] if for_page else _short(c["text"], 48),
                 "kind": "入选" if c["kind"] == "inclusion" else "排除",
                 **({"effect": c["effect"]} if for_page else {}),
                 "verdict": CRIT_ZH[c["kind"]][c["effect"]],
                 "reason": (c.get("evidence") or "") if for_page else _short(c.get("evidence"), 70),
                 **({"needs": str(c["needs"]) if for_page else _short(str(c["needs"]), 40)}
                    if c.get("needs") and c["effect"] == "unknown" else {})}
                for c in crit[:max_criteria]]
            omitted = len(crit) - len(out["criteria"])
            if omitted:
                out["criteria_omitted"] = omitted
    return out


def _match_say(title: str, result: dict) -> str:
    counts = result["counts"]
    verdict = VERDICT_ZH.get(result["verdict"], VERDICT_ZH["uncertain"])
    parts = [f"《{_short(title, 65)}》逐条核对结果：{verdict}。"]
    if counts["blocks"]:
        blockers = [c for c in result["criteria"] if c["effect"] == "blocks"]
        inclusion = sum(c["kind"] == "inclusion" for c in blockers)
        exclusion = len(blockers) - inclusion
        groups = []
        if inclusion:
            groups.append(f"{inclusion} 条入选条件不符合")
        if exclusion:
            groups.append(f"{exclusion} 条有排除情况")
        reasons = [_short(c["evidence"] or c["text"], 48).rstrip("。；") for c in blockers[:3]]
        parts.append(f"主要是 {'、'.join(groups)}：{'；'.join(reasons)}。")
    if counts["unknown"]:
        parts.append(f"还有 {counts['unknown']} 条待确认。")
    if counts["pass"]:
        parts.append(f"其余 {counts['pass']} 条符合或没有发现排除情况。" if counts["blocks"] or counts["unknown"]
                     else f"{_count_text(counts)}。")
    parts.append(f"{NOTICE}。")
    return "".join(parts)


def _fit_size(data: dict, key: str) -> dict:
    """Shed the least important detail until the JSON fits MAX_BODY (the transport would cut it mid-way)."""
    for _ in range(60):
        if len(json.dumps(data, ensure_ascii=False)) <= MAX_BODY:
            break
        items = data[key]
        if key == "runs":
            fat = max((r for r in items if r.get("criteria")), key=lambda r: len(r["criteria"]), default=None)
            if fat is not None:
                fat["criteria"].pop()
                fat["criteria_omitted"] = fat.get("criteria_omitted", 0) + 1
            elif len(items) > 1:
                items.pop()
            else:
                break
        elif items:
            items.pop()
        else:
            break
        data["truncated"] = True
    return data


# ---------------------------------------------------------------- handlers

async def trial_prescreen(ctx, args: dict) -> dict:
    limit = max(1, min(10, int(args.get("limit") or 5)))
    res = trials_view(ctx.patient, with_match=False, prostate_only=False)
    fits = [card for card in res["trials"] if card["fit_status"] != "ineligible"]
    shown = fits[:limit]
    data = {"trials": [v2.summary(card) for card in shown], "counts": res["counts"], "total_trials": len(res["trials"]),
            "notice": f"这只是初筛，不代表能入组。{NOTICE}。"}
    say = (f"按现有资料初筛，有 {len(fits)} 个试验您可能适合或还要确认。" if fits
           else "按现有资料初筛，目前没有您可能适合的试验。") + f"{NOTICE}。"
    out = {"data": _fit_size(data, "trials"), "say": say, "as_of": clock.real.iso()}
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
            return {"data": data, "card": card, "say": _match_say(trial["title_zh"], matching.public_result(current)),
                    "as_of": clock.real.iso()}
    if "confirm_token" not in args:
        summary = cat.consent_summary(trial_id, store, trial=trial)
        data = {"status": "awaiting_confirmation", "trial_id": trial_id, "already": False, "historical": False}
        if force:
            data["force"] = summary["force"] = True
        card = cards_mod.create(ctx.patient, "confirm.trial", summary["title"], summary)
        return {"data": data, "card": card, "cards": [card], "say": "请在确认卡上选择是否开始逐条核对。"}
    confirmations.consume(ctx.patient, "trial", trial_id, args["confirm_token"])
    minutes = cat.match_duration(trial, store)
    eta = f"大约 {minutes} 分钟"
    title = trial["title_zh"]
    if store is not None and not force:
        for j in store.for_patient(ctx.patient, trial_id, latest_only=True):
            if not _current(j, trial=trial):
                continue
            if j["status"] in ("queued", "running"):
                progress = "已在排队" if j["status"] == "queued" else "正在逐条核对"
                return {"data": {**_run_summary(j), "already": True, "historical": False, "duration_min_est": minutes},
                        "say": f"《{title}》的核对{progress}，沿用原来的任务。{NOTICE}。",
                        "as_of": clock.real.iso()}
    summary = cat.patient_summary(ctx.patient)
    try:
        async with asyncio.timeout(START_TIMEOUT):
            r = await ad.start(summary, trial, patient=ctx.patient)
    except TimeoutError:
        log.warning("timed out waiting for trial submission")
        raise ToolError("unavailable", "核对请求已尝试提交，现在还无法确认是否受理。请先查看核对进度。",
                        stage="unknown", trial_id=trial_id) from None
    except Unavailable:
        log.warning("trial matching service unavailable")
        raise ToolError("unavailable", matching.failure_message("unavailable"), retry=True,
                        stage="unavailable", trial_id=trial_id) from None
    pos = r.get("queue_position", 0)
    data = {"job_id": r["job_id"], "trial_id": trial_id, "title": title, "status": r["status"],
            "queue_position": pos, "eta_min": [minutes, minutes], "duration_min_est": minutes, "notice": NOTICE,
            "already": False, "historical": False}
    progress = "正在逐条核对" if r["status"] == "running" else f"已进入核对队列，开始后预计{eta}出结果"
    say = f"《{title}》{progress}。{NOTICE}。"
    return {"data": data, "say": say, "as_of": clock.real.iso()}


def _historical_say(job, title):
    if job["status"] == "done":
        finished = _finished_at(job)
        when = f"{finished[:10]} 完成的历史核对" if finished else "完成日期待核对的历史核对"
        return (f"{when}。{_match_say(title, matching.public_result(job))}"
                "请以当前初筛为准，重新核对需要您同意。")
    return f"{job['started_at'][:10]} 开始的逐条核对用的是旧资料。按当前资料重新核对需要您同意。"


def refresh_start_replay(patient, result):
    data = result.get("data", {})
    job_id = data.get("job_id")
    if data.get("status") == "awaiting_confirmation":
        card = get_card(patient, result["card"]) if result.get("card") else None
        if card and card["data"].get("status") == "declined":
            return {key: value for key, value in result.items() if key not in {"card", "cards"}} | {
                "data": {**data, "status": "declined", "already": True}, "say": "好，那先不核对了。"}
        return {**result, "data": {**data, "already": True},
                "say": "已生成这项核对的确认卡，仍需您本人确认。"}
    store = _store(adapter()) if job_id else None
    job = store.get(job_id) if store else None
    if data.get("status") == "already_current" and job and job["patient"] == patient and _current(job):
        return result
    if not job or job["patient"] != patient or job["status"] == "failed" or _current(job):
        return {**result, "data": {**data, "already": True},
                "say": "这项核对已经提交过。请查看已有核对进度。"} if job_id else result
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
             for job in jobs[:5]]
    runs = [_run_summary(j, with_criteria=(i < 2), historical=stale[i]) for i, j in enumerate(jobs[:5])]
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
        if not runs and len(json.dumps(trial, ensure_ascii=False)) <= 2500:
            data["trial"] = trial
    for run in runs:
        if trial := _card_for(ctx.patient, run["trial_id"], store=catalogue):
            run.update({key: trial[key] for key in ("registry", "title_zh", "title_en", "fit_status", "assessment_status", "plain")})
    if not runs:
        out["say"] = trial["plain"] + "还没有做过平台逐条核对。" if trial_id else "还没有做过逐条核对。您可以先看看初筛结果。"
        return out

    head = runs[0]
    if head.get("historical"):
        say = _historical_say(jobs[0], head["title"])
    elif head["status"] in ("queued", "running"):
        minutes = cat.match_duration(cat.get(head["trial_id"], catalogue=catalogue) or {}, store)
        head["duration_min_est"] = minutes
        say = f"《{head['title']}》的核对已安排，开始后大约 {minutes} 分钟出结果，我会告诉您。{NOTICE}。"
    elif head["status"] == "failed":
        say = f"《{head['title']}》{head['error']['message']}"
    else:
        say = _match_say(head["title"], matching.public_result(jobs[0]))
    out.update(data=_fit_size(data, "runs"), say=say)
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
        when = f"{finished[:10]} 的" if finished else "日期待核对的"
        history = [_run_summary(job, max_criteria=None, for_page=True, historical=True)]
        trial = _card_for(patient, tid, history=history)
        card = _make_card(patient, "push.trial", title, trial) if trial else None
        _post(patient, f"《{_short(title, 64)}》有一次{when}历史核对。{NOTICE}。",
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
        summary = f"{when}核对完了：{VERDICT_ZH[verdict]}。"
        if count_text:
            summary += f"{count_text}。"
        summary += f"{NOTICE}。"
        speak = f"“{_short(title, 116 - len(summary))}”{summary}"
        hint = _short("试验逐条核对已完成。先用 trial_match_result 现查，按 say 告诉他结论和挡住入组的原因，再说明待确认的项目；"
                      f"要说明“{NOTICE}”。不要说他能入组。", 590)
        _post(patient, speak, hint, card)
        bus.publish({"kind": "trial.match_result", "source": "system", "actor": {"type": "trial", "id": tid},
                     "target": {"type": "patient", "id": patient}, "data": {"trial_id": tid, "verdict": verdict},
                     "text": f"{patient} 的试验 {tid} 逐条核对完成：{VERDICT_SHORT[verdict]}"})
    else:
        reason = matching.failure_message((res.get("error") or {}).get("code"))
        speak = f"《{title}》{reason}"
        hint = "试验逐条核对失败。用 trial_match_result 看一眼状态，用一句话说明没完成、不是他的问题，问他要不要再试一次；不要编造结果。"
        _post(patient, speak, hint, None)


def _post(patient: str, speak: str, hint: str, card: str | None) -> None:
    inbox_mod.post(patient, "trial", speak, hint, card=card, priority="normal")


# ---------------------------------------------------------------- views

def _latest_runs(patient: str) -> dict[str, dict]:
    store = _store(adapter())
    return {j["trial_id"]: j for j in store.for_patient(patient, latest_only=True)} if store is not None else {}


def trials_view(patient: str = ids.ZHOU, *, with_match=True, prostate_only=True) -> dict:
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
        if prostate_only and patient == ids.ZHOU and not v2.view.concerns_prostate_cancer(row):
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


def orbit_trials(patient: str = ids.ZHOU, limit: int = 8) -> list[dict]:
    """Orbit-view segment entries for the star map: `category` is always `trial`."""
    res = cat.prescreen_patient(patient)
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


def patient_card_trials(patient: str = ids.ZHOU) -> dict:
    """`trials` part of GET /api/v1/patients/{id} (operator person card)."""
    res = cat.prescreen_patient(patient)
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
