"""Adapter protocols and the selector (P0). Platform and fake implementations live in
memory.py (C1), frontier.py (C2), matching.py (C3)."""
from __future__ import annotations

import importlib
from datetime import datetime
from typing import Protocol

from ..config import CONFIG


class Unavailable(Exception):
    """The platform could not be reached or refused; tools turn this into error code `unavailable`."""


def response_object(response, expected=dict):
    """Decode a platform envelope and validate the data container."""
    try:
        body = response.json()
    except ValueError:
        raise Unavailable("platform returned a non-JSON body") from None
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, expected):
        raise Unavailable("platform returned an unexpected response shape")
    return data


class MemoryAdapter(Protocol):
    async def open_context(self, subject: str) -> dict: ...
    async def remember(self, subject: str, text: str, category: str | None, source_text: str | None) -> dict: ...
    async def recall(self, subject: str, query: str, limit: int = 8) -> list[dict]: ...
    async def forget(self, subject: str, line_id: str | None, text: str | None) -> dict: ...
    async def restore(self, subject: str, line_id: str) -> dict: ...
    async def list(self, subject: str) -> dict: ...
    async def submit_turn(self, subject: str, turn: list[dict]) -> dict: ...
    async def overview(self, subject: str) -> dict: ...


class FrontierAdapter(Protocol):
    async def recent(self, since: datetime | None, limit: int) -> list[dict]: ...
    async def search(self, query: str, limit: int) -> list[dict]: ...


class MatchingAdapter(Protocol):
    async def start(self, patient_summary: str, trial: dict) -> dict: ...
    async def result(self, job_id: str) -> dict: ...


_cache: dict[str, object] = {}


def _get(kind: str, mode: str):
    if mode not in {"platform", "fake"}:
        raise ValueError(f"Invalid {kind} integration mode")
    key = f"{kind}:{mode}"
    if key not in _cache:
        mod = importlib.import_module(f"superline.integrations.{kind}")
        cls = getattr(mod, "PlatformAdapter" if mode == "platform" else "FakeAdapter")
        _cache[key] = cls(persistent=True) if kind == "memory" and mode == "fake" else cls()
    return _cache[key]


def get_memory() -> MemoryAdapter:
    return _get("memory", CONFIG.memory)


def get_frontier() -> FrontierAdapter:
    return _get("frontier", CONFIG.frontier)


def get_matching() -> MatchingAdapter:
    return _get("matching", CONFIG.matching)


async def close_adapters():
    for adapter in _cache.values():
        close = getattr(adapter, "aclose", None)
        if close:
            await close()
    _cache.clear()
