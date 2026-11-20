"""Wall time for patient care and a separately adjustable population clock.

Simulated time advances at `rate` simulated seconds per wall second from an anchor. The time machine
(`advance`) jumps forward; listeners registered with `on_advance` replay the skipped span
(the population engine generates the events of those days). Simulated time is persisted
in the `meta` table by `save()` / `restore()`.
"""
from __future__ import annotations

import inspect
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

TZ = timezone(timedelta(hours=8))
WALL_TZ = ZoneInfo("Asia/Shanghai")


class RealClock:
    def now(self) -> datetime:
        return datetime.now(WALL_TZ)

    def today(self) -> date:
        return self.now().date()

    def iso(self, d: datetime | None = None) -> str:
        return iso(d if d is not None else self.now())


real = RealClock()

_anchor_sim: datetime = datetime(2026, 11, 18, 8, 0, tzinfo=TZ)
_anchor_wall: float = time.time()
_rate: float = 1.0
_listeners: dict = {}
_rate_listeners: list = []


def _parse(s: str) -> datetime:
    d = datetime.fromisoformat(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=TZ)
    return d.astimezone(TZ)


def init(start_iso: str, rate: float = 1.0) -> None:
    """Set the clock to `start_iso` now (used at first start and by tests)."""
    global _anchor_sim, _anchor_wall, _rate
    _anchor_sim, _anchor_wall, _rate = _parse(start_iso), time.time(), float(rate)


def now() -> datetime:
    return _anchor_sim + timedelta(seconds=(time.time() - _anchor_wall) * _rate)


def today() -> date:
    return now().date()


def iso(d: datetime | None = None) -> str:
    return (d or now()).astimezone(TZ).isoformat(timespec="seconds")


def rate() -> float:
    return _rate


def set_rate(r: float) -> None:
    """Change speed without a jump: re-anchor at the current simulated time."""
    global _anchor_sim, _anchor_wall, _rate
    if r <= 0:
        raise ValueError("rate must be positive")
    cur = now()
    _anchor_sim, _anchor_wall, _rate = cur, time.time(), float(r)
    for fn in list(_rate_listeners):
        fn(_rate)


def on_advance(fn, *, key=None):
    """Replace the previous listener with this key and return its unsubscribe function."""
    key = fn if key is None else key
    subscription = (fn,)
    _listeners[key] = subscription

    def unsubscribe():
        if _listeners.get(key) is subscription:
            del _listeners[key]
    return unsubscribe


def off_advance(key):
    """Remove a named lifespan listener."""
    _listeners.pop(key, None)


def on_rate(fn) -> None:
    _rate_listeners.append(fn)


async def advance(days: float = 0, hours: float = 0) -> tuple[datetime, datetime]:
    """Time machine: jump forward and let listeners replay the span. Returns (old, new)."""
    global _anchor_sim, _anchor_wall
    delta = timedelta(days=days, hours=hours)
    if delta.total_seconds() <= 0:
        raise ValueError("can only move forward")
    old = now()
    new = old + delta
    _anchor_sim, _anchor_wall = new, time.time()
    for (fn,) in list(_listeners.values()):
        res = fn(old, new)
        if inspect.isawaitable(res):
            await res
    return old, new


def state() -> dict:
    return {"sim_time": iso(), "rate": _rate}


def save(conn) -> None:
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('clock', ?)", (f"{iso()}|{_rate}",))


def restore(conn, default_start: str) -> None:
    row = conn.execute("SELECT value FROM meta WHERE key='clock'").fetchone()
    if row:
        s, r = row[0].split("|")
        init(s, float(r))
    else:
        init(default_start, 1.0)


def reset_listeners() -> None:
    """Tests only."""
    _listeners.clear()
    _rate_listeners.clear()
