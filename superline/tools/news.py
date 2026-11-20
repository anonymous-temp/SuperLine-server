"""C2 · news_* tool handlers (docs/contracts/04-tools.md). Registered by the MCP transport."""
from __future__ import annotations

import logging

from .. import clock
from ..integrations import frontier
from ..integrations.base import Unavailable

from .registry import ToolError

log = logging.getLogger("superline.news")
NOT_ADVICE = "这些是公开的研究进展，不是治疗建议。是否适用于您，请与医生确认。"


def _unavailable() -> ToolError:
    return ToolError("unavailable", "现在取不到前沿动态，稍后再试。", True)


async def news_search(ctx, args: dict) -> dict:
    query = (args.get("query") or "").strip() or None
    limit = int(args.get("limit") or 3)
    try:
        items, timed_out = await frontier.search_for(ctx.patient, query, limit)
    except Unavailable as e:
        log.info("news_search unavailable: %s", e)
        raise _unavailable()
    if timed_out:
        say = "前沿检索超时，只列出已核对的进展。" if items else "前沿检索超时，暂时没有可返回的已核对进展。"
    elif items:
        say = NOT_ADVICE
    else:
        say = "没有找到符合这个话题的新进展。" if query else "没有找到和您的病情、用药直接相关的新进展。"
    return {"data": {"items": items, "disclaimer": frontier.DISCLAIMER, "timed_out": timed_out},
            "say": say, "as_of": clock.real.iso()}


async def news_for_me(ctx, args: dict) -> dict:
    items = frontier.todays_pushes(ctx.patient)
    res = {"data": {"items": items, "disclaimer": frontier.DISCLAIMER}, "as_of": clock.real.iso()}
    if items:
        res["say"] = NOT_ADVICE
        if items[-1].get("card"):
            res["card"] = items[-1]["card"]
    else:
        res["say"] = "今天没有新的进展可以分享。"
    return res


async def news_feedback(ctx, args: dict) -> dict:
    fb = args.get("feedback")
    if fb not in ("less", "not_this_kind", "useful"):
        raise ToolError("invalid_argument", "反馈只能是少推点、这类不看或这条有用。")
    try:
        r = frontier.record_feedback(ctx.patient, fb, args.get("item_id"))
    except KeyError:
        raise ToolError("not_found", "没有找到这条推送。")
    if fb == "not_this_kind" and r["topic"] is None:
        return {"data": {"status": "not_recorded", **r}, "say": "请指出具体哪条推送，才能记下不想看的主题。"}
    say = {"less": "记下了，以后少推一些。", "not_this_kind": "记下了，这一类以后不再推。", "useful": "记下了，这条对您有用。"}[fb]
    return {"data": {"status": "recorded", **r}, "say": say}


HANDLERS = {"news_search": news_search, "news_for_me": news_for_me, "news_feedback": news_feedback}
