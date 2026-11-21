"""Structured failure counts and bounded, allowlisted samples."""
from collections import Counter
from json import JSONDecodeError

import httpx

from .records import trial_id


class InvalidField(ValueError):
    def __init__(self, field, guidance, *, category=None):
        super().__init__(f"{field}: {guidance}")
        self.category = category or field


class BudgetExhausted(TimeoutError):
    def __init__(self, status=None):
        super().__init__()
        self.status = status


def safe_id(value):
    try:
        return trial_id(value)
    except ValueError:
        return None


class Errors(Counter):
    """Retain the existing terminal totals alongside diagnostic breakdowns."""
    def __init__(self, saved=None):
        saved = saved or {}
        super().__init__(saved.get("errors", {}))
        self.counts = {group: dict(counts) for group, counts in saved.get("error_counts", {}).items()}
        self.samples = {group: list(samples) for group, samples in saved.get("error_samples", {}).items()}
        self.successes = saved.get("successes", 0)
        self.retry_pending = saved.get("retry_pending", False)

    def record(self, group, exc=None, *, tid=None, kind=None, terminal=True):
        sample = {}
        if isinstance(exc, InvalidField):
            kind, label = "validation", f"field:{exc.category}"
            sample["field"] = exc.category
        elif isinstance(exc, BudgetExhausted):
            kind = label = "budget_exhausted"
            if exc.status is not None:
                sample["status"] = exc.status
        elif isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            kind, label = "http_status", f"http:{status}"
            sample["status"] = status
        elif isinstance(exc, (httpx.TimeoutException, TimeoutError)):
            kind = label = "timeout"
        elif isinstance(exc, (JSONDecodeError, UnicodeDecodeError)):
            kind = label = "json"
        else:
            kind = label = kind or type(exc).__name__
        sample["type"] = kind
        if tid := safe_id(tid):
            sample["trial_id"] = tid
        if terminal:
            self[group] += 1
            status = sample.get("status", 0)
            self.retry_pending |= (
                isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, TimeoutError))
                or 500 <= status <= 599
                or (status == 429 and group.startswith("ctgov:"))
                or group in ("internal", "interrupted")
            )
        self._merge_details(group, {label: 1}, [sample])

    def _merge_details(self, group, counts, samples):
        group_counts = self.counts.setdefault(group, {})
        for label, count in counts.items():
            group_counts[label] = group_counts.get(label, 0) + count
        group_samples = self.samples.setdefault(group, [])
        group_samples.extend(samples[:3 - len(group_samples)])

    def absorb(self, other):
        self.update(other)
        for group, counts in getattr(other, "counts", {}).items():
            self._merge_details(group, counts, other.samples[group])
        self.successes += getattr(other, "successes", 0)
        self.retry_pending |= getattr(other, "retry_pending", False) or any(
            group not in getattr(other, "counts", {}) and not group.endswith(":missing_key") for group in other)

    def report(self):
        return {"errors": dict(self),
                "error_counts": {group: dict(counts) for group, counts in self.counts.items()},
                "error_samples": {group: list(samples) for group, samples in self.samples.items()},
                "retry_pending": self.retry_pending}

    def checkpoint(self):
        return {**self.report(), "successes": self.successes}
