"""C2 · news_* tool handlers (docs/contracts/04-tools.md). Registered lazily with S1's registry."""
from __future__ import annotations

import logging

from .. import clock
from ..integrations import frontier
from ..integrations.base import Unavailable

try:  # S1 provides these; until it is merged the handlers are still importable and testable
    from .registry import ToolError, register
except ImportError:  # pragma: no cover
    class ToolError(Exception):
        def __init__(self, code: str, message: str, retry: bool = False):
            super().__init__(message)
            self.code, self.message, self.retry = code, message, retry

    register = None

log = logging.getLogger("superline.news")
NOT_ADVICE = "这些是公开的研究进展，不是治疗建议；不要替他下结论。"


def _unavailable() -> ToolError:
    return ToolError("unavailable", "现在取不到前沿动态，稍后再试。", True)


async def news_search(ctx, args: dict) -> dict:
    query = (args.get("query") or "").strip() or None
    limit = int(args.get("limit") or 3)
    try:
        items = await frontier.search_for(ctx.patient, query, limit)
    except Unavailable as e:
        log.info("news_search unavailable: %s", e)
        raise _unavailable()
    say = NOT_ADVICE if items else "没有找到和他的病情、用药直接相关的新进展。"
    return {"data": {"items": items, "disclaimer": frontier.DISCLAIMER}, "say": say, "as_of": clock.iso()}


async def news_for_me(ctx, args: dict) -> dict:
    items = frontier.todays_pushes(ctx.patient)
    res = {"data": {"items": items, "disclaimer": frontier.DISCLAIMER}, "as_of": clock.iso()}
    if items:
        res["say"] = NOT_ADVICE
        if items[-1].get("card"):
            res["card"] = items[-1]["card"]
    else:
        res["say"] = "今天没有新的要推给他。"
    return res


async def news_feedback(ctx, args: dict) -> dict:
    fb = args.get("feedback")
    if fb not in ("less", "not_this_kind", "useful"):
        raise ToolError("invalid_argument", "反馈只能是少推点、这类不看或这条有用。")
    try:
        r = frontier.record_feedback(ctx.patient, fb, args.get("item_id"))
    except KeyError:
        raise ToolError("not_found", "没有找到这条推送。")
    say = {"less": "记下了，以后少推一些。", "not_this_kind": "记下了，这一类以后不再推。", "useful": "记下了，这条对他有用。"}[fb]
    return {"data": {"status": "recorded", **r}, "say": say}


HANDLERS = {"news_search": news_search, "news_for_me": news_for_me, "news_feedback": news_feedback}

if register is not None:
    for _name, _fn in HANDLERS.items():
        register(_name, _fn)
    frontier.register()
