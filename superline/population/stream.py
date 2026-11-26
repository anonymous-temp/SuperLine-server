"""Bounded event sampling, exact window totals and resumable SSE batches."""
from collections import Counter, defaultdict, deque
from random import Random
from time import monotonic, time_ns

from superline import clock
from .counters import MOMENTS

LIMIT = 200
INTERVAL = .1
PRIORITY_PREFIXES = ("xiaoyin.", "frontier.", "trial.", "system.")


class Stream:
    def __init__(self, state):
        self.state = state
        self.history = deque(maxlen=600)
        self.pending = deque()
        self.seq = time_ns() // 1_000_000
        self.released = self.seq
        self.next_release = 0.0
        self.deferred = False
        self.rng = Random(20261118)
        self.day = ""
        self.daily = Counter()
        self._clear()

    def _clear(self):
        self.regular = []
        self.priority = []
        self.size = 0
        self.regular_count = 0
        self.counts = defaultdict(Counter)
        self.current = defaultdict(Counter)
        self.fields = Counter()
        self.flows = Counter()
        self.group_flows = Counter()

    def receive(self, event):
        with self.state.lock:
            self._receive(event)

    def _receive(self, event):
        day = event["sim_time"][:10]
        if day >= self.day:
            if day != self.day:
                self.day = day
                self.daily.clear()
            self.daily["events_today"] += 1
            if event["kind"] == "xiaoyin.memory_add":
                self.daily["memory_added_today"] += 1
            if event["kind"] == "xiaoyin.memory_forget":
                self.daily["memory_forgotten_today"] += 1
        self.size += 1
        if (event["kind"].startswith(PRIORITY_PREFIXES) or self.state.is_live(event["actor"]["id"])
                or self.state.is_live((event.get("target") or {}).get("id"))):
            self.priority.append(event)
            return
        self.regular_count += 1
        if len(self.regular) < LIMIT:
            self.regular.append(event)
        else:
            slot = self.rng.randrange(self.regular_count)
            if slot < LIMIT:
                self.regular[slot] = event

    def totals(self):
        daily = self.daily if self.day == clock.today().isoformat() else {}
        return {"patients": self.state.n, "doctors": self.state.doctors,
                **{key: daily.get(key, 0) for key in ("events_today", "memory_added_today", "memory_forgotten_today")}}

    def seal(self):
        with self.state.lock:
            self._seal()

    def _seal(self):
        if not self.size and not self.counts and not self.current and not self.flows and not self.group_flows:
            return
        # Select the priority events first, then fill the final frame with reservoir samples.
        priority_frames = max(1, (len(self.priority) + LIMIT - 1) // LIMIT)
        selected = self.priority + self.regular[:priority_frames * LIMIT - len(self.priority)]
        selected.sort(key=lambda event: event["id"])
        counts = {}
        for key, delta in self.counts.items():
            if key in self.state.counters.moments:
                end = self.state.counters.moments[key]
                # Use the difference of the two wire totals. A binary64 client adding the
                # delta reconstructs the exact next wire total, without accumulating drift.
                counts[key] = {m: end[m] / scale - (end[m] - delta[m]) / scale if scale != 1 else delta[m]
                               for m, scale in MOMENTS.items()}
            else:
                counts[key] = dict(delta)
        now = clock.iso()
        for start in range(0, max(1, len(selected)), LIMIT):
            self.seq += 1
            first = start == 0
            self.pending.append({
                "seq": self.seq, "sim_time": now, "server_time": now, "today": now[:10],
                "rate": clock.rate(), "events": selected[start:start + LIMIT],
                "dropped": self.size - len(selected) if first else 0,
                "counts": counts if first else {},
                "current": {key: dict(change) for key, change in self.current.items()} if first else {},
                "field_counts": dict(self.fields) if first else {},
                "levels": self.state.level_counts(),
                "flows": [[old, new, n] for (old, new), n in self.flows.items()] if first else [],
                "groups": list(self.state.group_counts),
                "group_flows": [[old, new, n] for (old, new), n in self.group_flows.items()] if first else [],
                "totals": self.totals(),
            })
        self._clear()

    def flush(self, *, paced=False):
        with self.state.lock:
            tick = monotonic()
            if self.deferred or paced and tick < self.next_release:
                return
            self._seal()
            if self.pending:
                self.history.append(self.pending.popleft())
                self.released = self.history[-1]["seq"]
                self.next_release = tick + INTERVAL

    def invalidate(self):
        """Force connected readers to obtain a fresh snapshot after an operator reset."""
        self.history.clear()
        self.pending.clear()
        self._clear()
        self.seq += 1
        self.released = self.seq

    def after(self, cursor):
        with self.state.lock:
            oldest = self.history[0]["seq"] if self.history else self.released + 1
            if cursor > self.seq or cursor < oldest - 1:
                return None
            return [batch for batch in self.history if batch["seq"] > cursor]
