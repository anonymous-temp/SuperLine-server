"""Trial tools (C3): `trial_prescreen`, `trial_match_start`, `trial_match_result`, plus the data the
给你看看 page (`trials_view`) and the star-map orbit (`orbit_trials`) need.

Handlers follow the S1 registry contract (docs/contracts/04-tools.md "Handler registry"):
`async def handler(ctx, args) -> {"data", "say"?, "card"?, "as_of"?, "warnings"?}`, errors as `ToolError`.
S1's registry, cards and inbox are imported defensively: until they are merged the module still imports
(tests supply fakes by monkeypatching `cards_mod` / `inbox_mod`), and `register_all()` is what S1's transport
or the commander calls once the registry exists. Importing this module registers when possible.
"""
from __future__ import annotations

import logging

from .. import bus, clock, ids
from ..integrations import base, matching
from ..integrations import trials_catalogue as cat
from ..integrations.base import Unavailable

log = logging.getLogger("superline.trials")

try:                                    # S1 provides these; fall back to local equivalents until merged
    from .registry import ToolContext, ToolError, register
    HAVE_REGISTRY = True
except ImportError:
    HAVE_REGISTRY = False

    class ToolError(Exception):         # same signature as the contract's ToolError
        def __init__(self, code: str, message: str, retry: bool = False):
            super().__init__(message)
            self.code, self.message, self.retry = code, message, retry

    ToolContext = None

    def register(name, handler):        # no registry yet
        return None

try:
    from ..appapi import cards as cards_mod
except ImportError:
    cards_mod = None
try:
    from ..appapi import inbox as inbox_mod
except ImportError:
    inbox_mod = None

NOTICE = cat.NOTICE
VERDICT_ZH = {"eligible": "看起来符合", "ineligible": "看起来不符合", "uncertain": "还不能确定"}
VERDICT_SHORT = {"eligible": "符合", "ineligible": "不符合", "uncertain": "不确定"}
CRIT_ZH = {"met": "符合", "not_met": "不符合", "uncertain": "不确定"}
MAX_BODY = 3000          # characters of JSON a result may carry (the transport truncates at 3,500)


def adapter():
    return base.get_matching()


# ---------------------------------------------------------------- confirm gate

def _confirm_helper():
    """S1's one-time-token check, if the appapi package has it. Contract: tokens are one-time, bound to
    (patient, trial_id), valid 10 minutes; the transport/registry also checks them for x-superline-confirm tools."""
    try:
        from ..appapi import confirm
    except ImportError:
        return None
    for name in ("consume", "check", "verify"):
        fn = getattr(confirm, name, None)
        if callable(fn):
            return fn
    return None


def _gate(ctx, trial_id: str, token: str | None) -> None:
    if not token:
        raise ToolError("confirm_required", "请先在 Super-Line 里点确认")
    fn = _confirm_helper()
    if fn is not None:
        fn(patient=ctx.patient, kind="trial", ref=trial_id, token=token)     # raises ToolError(confirm_invalid | confirm_expired)


# ---------------------------------------------------------------- helpers

def _short(s: str, n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _make_card(patient: str, type_: str, title: str, data: dict) -> str | None:
    if cards_mod is None:
        return None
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
        return f"如果你想让我逐条核对，我会先请你在 Super-Line 里确认。{NOTICE}。"
    return f"补上这些信息后更好判断；想让我逐条核对，我会先请你在 Super-Line 里确认。{NOTICE}。"


def _run_summary(j: dict, with_criteria: bool = True, max_criteria: int = 10) -> dict:
    t = cat.get(j["trial_id"]) or {}
    out = {"job_id": j["job_id"], "trial_id": j["trial_id"], "title": t.get("title_zh", j["trial_id"]), "status": j["status"],
           "started_at": j["started_at"], "notice": NOTICE}
    res = j.get("result") or {}
    if j["status"] in ("queued", "running"):
        out["progress"] = "排队中" if j["status"] == "queued" else "平台正在逐条核对，通常要 15 到 40 分钟"
    elif j["status"] == "failed":
        out["error"] = {"where": (res.get("error") or {}).get("where"), "message": _short((res.get("error") or {}).get("message", ""), 120)}
        out["finished_at"] = res.get("finished_at")
    else:
        out["verdict"] = res.get("verdict")
        out["verdict_zh"] = VERDICT_ZH.get(res.get("verdict"), "")
        out["counts"] = res.get("counts")
        out["finished_at"] = res.get("finished_at")
        out["open_questions"] = [_short(str(q), 40) for q in (res.get("open_questions") or [])][:6]
        if with_criteria:
            crit = res.get("criteria") or []
            rank = {"not_met": 0, "uncertain": 1, "met": 2}
            crit = sorted(crit, key=lambda c: (rank[c["verdict"]], crit.index(c)))
            out["criteria"] = [{"text": _short(c["text"], 70), "kind": "入选" if c["kind"] == "inclusion" else "排除",
                                "verdict": CRIT_ZH[c["verdict"]], "reason": _short(c.get("evidence", ""), 70),
                                **({"needs": _short(str(c["needs"]), 40)} if c.get("needs") and c["verdict"] == "uncertain" else {})}
                               for c in crit[:max_criteria]]
            if len(crit) > max_criteria:
                out["criteria_omitted"] = len(crit) - max_criteria
    return out


def _fit_size(data: dict, key: str) -> dict:
    """Shed the least important detail until the JSON fits MAX_BODY (the transport would cut it mid-way)."""
    import json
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
    res = cat.prescreen_patient(ctx.patient)
    fits = [r for r in res["trials"] if r["status"] in ("eligible", "uncertain")]
    shown = fits[:limit]
    items = [_fit_item(r) for r in shown]
    card = None
    if shown:
        top = shown[0]
        card = _make_card(ctx.patient, "push.trial", items[0]["title"],
                          {"trial_id": top["trial_id"], "title": items[0]["title"], "why": items[0]["why"],
                           "unknown": items[0]["unknown"], "next_step": _next_step(top["status"])})
    data = {"trials": items, "counts": res["counts"], "total_trials": len(res["trials"]),
            "notice": f"这只是初筛，不代表能入组。{NOTICE}。"}
    data = _fit_size(data, "trials")
    say = (f"按现有资料初筛，有 {len(fits)} 个试验他可能适合或还要确认，其余 {res['counts']['ineligible']} 个看起来不符合。" if fits
           else "按现有资料初筛，目前没有他可能适合的试验。") + f"这只是初筛，{NOTICE}。"
    out = {"data": data, "say": say, "as_of": clock.iso()}
    if card:
        out["card"] = card
    return out


async def trial_match_start(ctx, args: dict) -> dict:
    trial_id = str(args.get("trial_id") or "").strip()
    trial = cat.get(trial_id)
    if trial is None:
        raise ToolError("not_found", "没有找到这个试验")
    _gate(ctx, trial_id, args.get("confirm_token"))
    ad = adapter()
    store = _store(ad)
    if store is not None:
        for j in store.for_patient(ctx.patient, trial_id):
            if j["status"] in ("queued", "running"):
                return {"data": {"status": j["status"], "job_id": j["job_id"], "trial_id": trial_id, "already": True,
                                 "progress": "已经在核对了，通常要 15 到 40 分钟", "notice": NOTICE},
                        "say": "这个试验已经在核对了，出结果我会告诉他。" + NOTICE + "。", "as_of": clock.iso()}
            if j["status"] == "done":
                s = _run_summary(j)
                return {"data": {**s, "already": True}, "say": f"这个试验已经核对过了：{VERDICT_ZH.get(s['verdict'], '')}。{NOTICE}。",
                        "as_of": clock.iso()}
    summary = cat.patient_summary(ctx.patient)
    try:
        r = await ad.start(summary, trial, patient=ctx.patient)
    except Unavailable as e:
        raise ToolError("unavailable", str(e) or "现在取不到试验核对服务，稍后再试", retry=True) from None
    pos = r.get("queue_position", 0)
    data = {"job_id": r["job_id"], "trial_id": trial_id, "title": trial["title_zh"], "status": r["status"],
            "queue_position": pos, "eta_min": [15, 40], "notice": NOTICE}
    say = ("已经开始逐条核对，大约要 15 到 40 分钟，出结果我会告诉他，期间不影响别的事。" if pos == 0 else
           "前面还有一个核对在进行，轮到这个时会自动开始，出结果我会告诉他。") + NOTICE + "。"
    return {"data": data, "say": say, "as_of": clock.iso()}


async def trial_match_result(ctx, args: dict) -> dict:
    trial_id = args.get("trial_id") or None
    ad = adapter()
    store = _store(ad)
    jobs = store.for_patient(ctx.patient, trial_id) if store is not None else []
    if not jobs:
        return {"data": {"runs": [], "notice": NOTICE},
                "say": "还没有做过逐条核对。想核对哪个试验，先用初筛看看，再请他确认。", "as_of": clock.iso()}
    runs = [_run_summary(j, with_criteria=(i < 2)) for i, j in enumerate(jobs[:5])]
    data = _fit_size({"runs": runs, "notice": NOTICE}, "runs")
    head = runs[0]
    if head["status"] in ("queued", "running"):
        say = "核对还在进行，平台通常要 15 到 40 分钟，到时我会主动告诉他。"
    elif head["status"] == "failed":
        say = "这次核对没有完成（平台那边出了问题），可以再试一次。"
    else:
        c = head.get("counts") or {}
        say = (f"逐条核对结果：{head['verdict_zh']}（符合 {c.get('met', 0)} 条，不符合 {c.get('not_met', 0)} 条，还不确定 {c.get('uncertain', 0)} 条）。"
               f"{NOTICE}。")
    return {"data": data, "say": say, "as_of": clock.iso()}


def _store(ad):
    svc = getattr(ad, "service", None)
    return getattr(svc, "store", None)


# ---------------------------------------------------------------- completion: inbox, card, event

def notify_done(job: dict) -> None:
    """Hook called by the match service when a job ends (done or failed)."""
    patient, tid = job["patient"], job["trial_id"]
    t = cat.get(tid) or {"title_zh": tid}
    title = t["title_zh"]
    res = job.get("result") or {}
    if job["status"] == "done":
        verdict = res.get("verdict", "uncertain")
        c = res.get("counts") or {}
        crit = res.get("criteria") or []
        why = [_short(x.get("evidence") or x["text"], 60) for x in crit if x["verdict"] == "met"][:4]
        unknown = [_short(str(x["needs"]), 40) for x in crit if x["verdict"] == "uncertain" and x.get("needs")][:4] \
            or [_short(str(q), 40) for q in (res.get("open_questions") or [])][:4]
        blockers = [_short(x["text"], 50) for x in crit if x["effect"] == "blocks"][:2]
        step = {"eligible": f"可以联系研究团队了解入组流程。{NOTICE}。",
                "ineligible": f"目前有不符合的条目，可以问问研究医生是否有例外。{NOTICE}。"}.get(
            verdict, f"把还缺的检查结果告诉研究医生，由医生判断。{NOTICE}。")
        card = _make_card(patient, "push.trial", title,
                          {"trial_id": tid, "title": title, "why": why or blockers, "unknown": unknown, "next_step": step})
        speak = _short(f"“{_short(title, 18)}”核对完了：{VERDICT_ZH[verdict]}，符合{c.get('met', 0)}条、不符合{c.get('not_met', 0)}条、不确定{c.get('uncertain', 0)}条。{NOTICE}。", 118)
        hint = _short("试验逐条核对已完成。先用 trial_match_result 现查，再用两三句话告诉他结论、哪几条不符合、哪几条还要补什么检查；"
                      f"要说明“{NOTICE}”。不要说他能入组。", 590)
        _post(patient, speak, hint, card)
        bus.publish({"kind": "trial.match_result", "source": "system", "actor": {"type": "trial", "id": tid},
                     "target": {"type": "patient", "id": patient}, "data": {"trial_id": tid, "verdict": verdict},
                     "text": f"{patient} 的试验 {tid} 逐条核对完成：{VERDICT_SHORT[verdict]}"})
    else:
        speak = "这次试验核对没能完成，是平台那边的问题，你的资料没有丢。需要的话我可以再试一次。"
        hint = "试验逐条核对失败。用 trial_match_result 看一眼状态，用一句话说明没完成、不是他的问题，问他要不要再试一次；不要编造结果。"
        _post(patient, speak, hint, None)


def _post(patient: str, speak: str, hint: str, card: str | None) -> None:
    if inbox_mod is None:
        log.warning("inbox not available; trial message not posted")
        return
    inbox_mod.post(patient, "trial", speak, hint, card=card, priority="normal")


# ---------------------------------------------------------------- views

def _latest_runs(patient: str) -> dict[str, dict]:
    ad = adapter()
    store = _store(ad)
    out: dict[str, dict] = {}
    if store is None:
        return out
    for j in store.for_patient(patient):
        out.setdefault(j["trial_id"], j)           # newest first
    return out


def trials_view(patient: str = ids.ZHOU, limit: int = 6) -> dict:
    """Data for 给你看看: trials he may fit, each with its match state; plain Chinese, no back-office terms."""
    res = cat.prescreen_patient(patient)
    runs = _latest_runs(patient)
    items, extra = [], 0
    for r in res["trials"]:
        has_run = r["trial_id"] in runs
        if r["status"] == "ineligible" and not has_run:
            continue
        if extra >= limit and not has_run:          # the cap applies to suggestions; trials he asked about always show
            continue
        items.append({**_fit_item(r), "fit_status": r["status"], "next_step": _next_step(r["status"]),
                      "match": _run_summary(runs[r["trial_id"]], max_criteria=8) if has_run else None})
        extra += 0 if has_run else 1
    return {"patient": patient, "trials": items, "counts": res["counts"], "notice": f"这只是初筛，不代表能入组。{NOTICE}。",
            "as_of": clock.iso()}


def orbit_trials(patient: str = ids.ZHOU, limit: int = 8) -> list[dict]:
    """Orbit-view segment entries for the star map: `category` is always `trial`."""
    res = cat.prescreen_patient(patient)
    runs = _latest_runs(patient)
    out, extra = [], 0
    for r in res["trials"]:
        j = runs.get(r["trial_id"])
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
    return {"counts": res["counts"],
            "matches": [{"trial_id": t, "status": j["status"], "verdict": (j.get("result") or {}).get("verdict"), "job_id": j["job_id"]}
                        for t, j in runs.items()]}


# ---------------------------------------------------------------- registration and startup

HANDLERS = {"trial_prescreen": trial_prescreen, "trial_match_start": trial_match_start, "trial_match_result": trial_match_result}
_hooked = False


def install_hooks() -> None:
    global _hooked
    if not _hooked:
        matching.DONE_HOOKS.append(notify_done)
        _hooked = True


def register_all() -> None:
    install_hooks()
    for name, fn in HANDLERS.items():
        register(name, fn)


async def startup() -> None:
    """Resume unfinished matches after a restart (registered with `superline.app.register_startup`)."""
    install_hooks()
    ad = adapter()
    fn = getattr(ad, "resume", None)
    if fn:
        n = await fn()
        if n:
            log.info("resumed %s unfinished trial match job(s)", n)


register_all()
try:
    from ..app import register_startup
    register_startup(startup)
except Exception:                         # noqa: BLE001 - app import problems must not hide the tools
    pass
