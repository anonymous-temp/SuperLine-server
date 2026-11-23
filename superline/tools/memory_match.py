"""Find which remembered line a patient means when he describes it loosely ("my follow-up preference").

The score is explainable, not a model call: the described core (generic words such as 偏好/称呼 removed) is
compared with each line by two-character coverage, exactly first and then through a small synonym table,
plus a small bonus when the generic word fits the line's kind (a preference sounds like "以后都约...").
"""
from __future__ import annotations

import re
import unicodedata

FLOOR = 0.6        # a line at or above this is a confident match
WEAK_FLOOR = 0.3   # below FLOOR but above this: offered as candidates, never acted on silently
MARGIN = 0.15      # lines within this of the best score are "close" and are listed together
SYNONYM_WEIGHT = 0.8
HINT_BONUS = 0.1

_LEADING = ("我的", "关于", "有关")
_GENERIC = ("偏好", "习惯", "称呼", "说法", "那一条", "这一条", "那条", "这条", "那件事", "这件事", "的事", "的记忆",
            "记忆", "设置", "安排", "时间", "情况", "信息", "内容", "那个", "这个", "一下", "关于", "有关", "我的", "我", "的")
_SYNONYMS = (("复查", "复诊", "复检", "回诊", "回院检查"), ("陪同人", "陪诊人", "陪诊", "陪同", "陪护"),
             ("抽血", "采血", "验血"), ("周", "星期", "礼拜"), ("上午", "早上", "早晨", "上半天"),
             ("下午", "午后", "下半天"))
_HINTS = (("偏好", re.compile(r"以后|都约|总是|一般|通常|喜欢|希望|偏好|习惯|想约|约")),
          ("习惯", re.compile(r"以后|总是|一般|通常|每[天周月早晚]|喜欢|习惯|爱")),
          ("称呼", re.compile(r"是|叫|称|喊")))


def squash(text: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKC", text or "").casefold() if ch.isalnum())


def _canonical(text: str) -> str:
    for group in _SYNONYMS:
        for word in sorted(group[1:], key=len, reverse=True):
            text = text.replace(word, group[0])
    return text


def _grams(text: str) -> set[str]:
    return {text[i:i + 2] for i in range(len(text) - 1)}


def _coverage(core: str, text: str) -> float:
    if not core or not text:
        return 0.0
    if len(core) == 1:
        return 0.5 if core in text else 0.0
    wanted = _grams(core)
    return len(wanted & _grams(text)) / len(wanted)


def _in_order(core: str, text: str) -> float:
    """1.0 when every character of the core appears in the text in order and close together, else 0."""
    if len(core) < 2:
        return 0.0
    start = text.find(core[0])
    while start != -1:
        pos = start
        for ch in core[1:]:
            pos = text.find(ch, pos + 1)
            if pos == -1:
                break
        else:
            if pos - start + 1 <= len(core) + 4:
                return 1.0
        start = text.find(core[0], start + 1)
    return 0.0


def _strip_generic(query: str) -> str:
    for lead in _LEADING:
        query = query.removeprefix(lead)
    for word in sorted(_GENERIC, key=len, reverse=True):
        query = query.replace(word, "")
    return query


def similarity(query: str, text: str) -> float:
    """How well a described line matches a stored one; above 1.0 means containment."""
    raw_query = str(query or "").strip()
    for lead in _LEADING:
        raw_query = raw_query.removeprefix(lead)
    q, t = squash(raw_query), squash(text)
    if not q or not t:
        return 0.0
    if q in t or t in q:
        return 1.0 + min(len(q), len(t)) / max(len(q), len(t))
    legacy = _coverage(q, t) if len(q) >= 2 else 0.0
    core = squash(_strip_generic(raw_query))
    base = 0.0
    if core:
        base = max(_coverage(core, t), 0.9 * _in_order(core, t),
                   SYNONYM_WEIGHT * _coverage(_canonical(core), _canonical(t)),
                   SYNONYM_WEIGHT * 0.9 * _in_order(_canonical(core), _canonical(t)))
        if base and core in t:
            base = 1.0
    if base:
        hint = next((pattern for word, pattern in _HINTS if word in raw_query), None)
        if hint and hint.search(text):
            base += HINT_BONUS
    return max(legacy, base)


def rank(query: str, lines: list[dict]) -> tuple[list[dict], bool]:
    """Return (candidates, confident). One confident candidate means act; several mean ask; none means not held.
    When nothing reaches FLOOR but some lines reach WEAK_FLOOR they come back as unconfident candidates to ask about."""
    scored = sorted(((similarity(query, line["text"]), line) for line in lines),
                    key=lambda pair: (-pair[0], pair[1]["line_id"]))
    if not scored or scored[0][0] < WEAK_FLOOR:
        return [], False
    top = scored[0][0]
    confident = top >= FLOOR
    floor = FLOOR if confident else WEAK_FLOOR
    close = [line for score, line in scored if score >= floor and score >= top - MARGIN][:4]
    return close, confident
