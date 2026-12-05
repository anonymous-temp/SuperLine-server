"""C2 · news_* tool handlers (docs/contracts/04-tools.md). Registered by the MCP transport."""
from __future__ import annotations

import logging

from .. import clock
from ..integrations import frontier
from ..integrations.base import Unavailable

from .registry import ToolError

log = logging.getLogger("superline.news")
FOUND = "找到这几条，出处在卡片上。"


def _unavailable() -> ToolError:
    return ToolError("unavailable", "新进展暂时查不了，等会儿再问我。", True)


async def news_search(ctx, args: dict) -> dict:
    query = (args.get("query") or "").strip() or None
    limit = int(args.get("limit") or 3)
    try:
        if args.get("scope") == "public":
            items, timed_out = await frontier.search_public(query, limit)
        else:
            items, timed_out = await frontier.search_for(ctx.patient, query, limit, public_fallback=args.get("scope") is None)
    except Unavailable as e:
        log.info("news_search unavailable: %s", e)
        raise _unavailable()
    if timed_out:
        say = "查得有点慢，先说已经看过的这几条。" if items else "这会儿没查出来，等会儿再问我。"
    elif items:
        say = "这是近期公开来源的报道，卡片附有日期和出处。" if all(it.get("personalized") is False for it in items) else FOUND
    else:
        say = "在当前来源中还没有查到相关进展。" if query or args.get("scope") == "public" else "最近没有跟你的病和用药直接相关的新进展。"
    return {"data": {"items": items, "timed_out": timed_out},
            "say": say, "as_of": clock.real.iso()}


async def news_for_me(ctx, args: dict) -> dict:
    items = frontier.todays_pushes(ctx.patient)
    res = {"data": {"items": items}, "as_of": clock.real.iso()}
    if items:
        res["say"] = FOUND
        if items[-1].get("card"):
            res["card"] = items[-1]["card"]
    else:
        try:
            related, empty, timed_out = await frontier.personal_news(ctx.patient)
        except Unavailable:
            raise _unavailable()
        res["data"]["items"] = frontier.news_tool_items(related[:3])
        if timed_out:
            res["data"]["timed_out"] = True
            res["say"] = "还没查完，过一会儿会多一些。" if related else "这次没查完，过一会儿再来看看。"
        else:
            res["say"] = "这几条与你相关，附有日期和出处。" if related else empty or "暂时没有与你相关的新进展。"
    return res


async def news_feedback(ctx, args: dict) -> dict:
    fb = args.get("feedback")
    if fb not in ("less", "not_this_kind", "useful"):
        raise ToolError("invalid_argument", "反馈只能是少推点、这类不看或这条有用。")
    try:
        r = frontier.record_feedback(ctx.patient, fb, args.get("item_id"))
    except KeyError:
        raise ToolError("not_found", "这条找不到了。")
    if fb == "not_this_kind" and r["topic"] is None:
        return {"data": {"status": "not_recorded", **r}, "say": "你说的是哪一条？告诉我，这类就少给你看。"}
    say = {"less": "记下了，以后少给你看一些。", "not_this_kind": "记下了，这类以后少给你看。", "useful": "好，记下了。"}[fb]
    return {"data": {"status": "recorded", **r}, "say": say}


HANDLERS = {"news_search": news_search, "news_for_me": news_for_me, "news_feedback": news_feedback}
