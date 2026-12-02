"""Open-web search and page reading for the conversation, through DeepSeek's tool APIs.

Both are read-only lookups of public pages. The argument of `web_read` is called `page`, not `url`: installed apps
leave a server tool out of the conversation when one of its arguments is named `url`.
"""
import logging

from ..integrations import deepseek_tools
from ..integrations.base import Unavailable
from .registry import ToolError

log = logging.getLogger("superline.web")
DEFAULT_RESULTS = 5
MAX_RESULTS = 10
# A result's lead can run to several thousand characters; the model reads the page itself when it needs more.
SUMMARY_CHARS = 700
PAGE_CHARS = 8000


def _refused(exc, what):
    reason = exc.reason if isinstance(exc, deepseek_tools.Refused) else "upstream"
    log.info("%s unavailable: %s", what, exc)
    if reason == "rate_limited":
        return ToolError("rate_limited", "查的人有点多，等会儿再试。", True)
    if reason == "timeout":
        return ToolError("unavailable", "查得太慢没结果，等会儿再试。", True)
    return ToolError("unavailable", "网上暂时查不了，等会儿再试。", True)


async def web_search(ctx, args):
    query = " ".join(str(args.get("query") or "").split())
    if not query:
        raise ToolError("invalid_argument", "请填写要搜索的内容")
    if len(query) > deepseek_tools.SEARCH_MAX_QUERY:
        raise ToolError("invalid_argument", f"搜索内容最多 {deepseek_tools.SEARCH_MAX_QUERY} 个字，请缩短后再查")
    limit = args.get("limit") or DEFAULT_RESULTS
    try:
        rows = await deepseek_tools.search(query, limit)
    except Unavailable as exc:
        raise _refused(exc, "web_search") from exc
    results = [{**row, "summary": row["summary"][:SUMMARY_CHARS]} for row in rows[:limit]]
    return {"data": {"query": query, "results": results},
            "say": "这是网上公开的内容，引用时带上出处。" if results else "网上没查到相关内容。"}


async def web_read(ctx, args):
    page = str(args.get("page") or "").strip()
    if not deepseek_tools.valid_page(page):
        raise ToolError("invalid_argument", "请给出完整的网页地址（http 或 https 开头）")
    start = args.get("start") or 0
    try:
        found = await deepseek_tools.fetch(page)
    except Unavailable as exc:
        raise _refused(exc, "web_read") from exc
    text = found["text"]
    part = text[start:start + PAGE_CHARS]
    more = start + PAGE_CHARS < len(text)
    data = {"page": page, "title": found["title"], "text": part, "start": start, "length": len(text)}
    if more:
        data["next_start"] = start + PAGE_CHARS
    if not part:
        return {"data": data, "say": "这个网页没读到正文。"}
    return {"data": data, "say": "网页正文较长，需要后面的内容时从 next_start 接着读。" if more else "这是网页的正文。"}


HANDLERS = {"web_search": web_search, "web_read": web_read}
