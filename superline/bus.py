"""In-process event bus. Envelope: docs/contracts/02-events.md.

`publish` stamps id / sim_time / wall_ms when missing and calls subscribers synchronously; subscribers
must be cheap (append to a buffer, update counters). The id high-water mark is persisted by
`save(conn)` and restored by `restore(conn)` so ids stay increasing across restarts.
"""
from __future__ import annotations

import collections
import threading
import time

from . import clock

_lock = threading.Lock()
_next_id = 1
_subs: list = []
_recent: collections.deque = collections.deque(maxlen=2000)


def reserve_id() -> int:
    """Allocate an ID before a write commits. Rolled-back writes may leave gaps."""
    global _next_id
    with _lock:
        value = _next_id
        _next_id += 1
        return value


def publish(event: dict) -> dict:
    global _next_id
    if "id" not in event:
        event["id"] = reserve_id()
    else:
        with _lock:
            _next_id = max(_next_id, int(event["id"]) + 1)
    event.setdefault("sim_time", clock.iso())
    event.setdefault("wall_ms", int(time.time() * 1000))
    event.setdefault("source", "system")
    _recent.append(event)
    for fn in list(_subs):
        try:
            fn(event)
        except Exception:  # a broken subscriber must not break publishers
            import logging
            logging.getLogger("superline.bus").exception("subscriber failed")
    return event


def subscribe(fn):
    _subs.append(fn)

    def unsubscribe():
        if fn in _subs:
            _subs.remove(fn)
    return unsubscribe


def recent(n: int = 100) -> list[dict]:
    return list(_recent)[-n:]


def forget_patient(patient: str) -> None:
    for event in list(_recent):
        if event.get("patient") == patient or (event.get("actor") or {}).get("id") == patient:
            _recent.remove(event)


def save(conn) -> None:
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('event_hwm', ?)", (str(_next_id),))


def restore(conn) -> None:
    global _next_id
    row = conn.execute("SELECT value FROM meta WHERE key='event_hwm'").fetchone()
    if row:
        _next_id = max(_next_id, int(row[0]))


def reset() -> None:
    """Tests only."""
    global _next_id
    _subs.clear()
    _recent.clear()
    _next_id = 1
