"""Request validation and ledger snapshots shared by every model family."""

from dataclasses import dataclass
from datetime import datetime, time
from math import isfinite

from superline import clock, ids, ledger


class RequestError(ValueError):
    """Invalid world-model request."""


def patient_id(req: dict) -> str:
    patient = req.get("patient")
    if (
        not isinstance(patient, str) or not ids.PATIENT_RE.fullmatch(patient)
        or not 1 <= ids.patient_num(patient)
    ):
        raise RequestError("患者编号不正确。")
    return patient


def timestamp(value: str, *, end_of_day: bool = False) -> datetime:
    if not isinstance(value, str):
        raise RequestError("日期或时间格式不正确。")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise RequestError("日期或时间格式不正确。") from exc
    if end_of_day and len(value) == 10:
        parsed = datetime.combine(parsed.date(), time.max)
    return parsed.replace(tzinfo=parsed.tzinfo or clock.TZ).astimezone(clock.TZ)


def cutoff(value: str, now: datetime) -> datetime:
    parsed = timestamp(value, end_of_day=True)
    if len(value) == 10 and parsed.date() == now.date():
        return now
    if parsed > now:
        raise RequestError("查询时间不能晚于现在。")
    return parsed


def integer(value, lower: int, upper: int, message: str) -> int:
    if type(value) is not int or not lower <= value <= upper:
        raise RequestError(message)
    return value


def number(value) -> float | None:
    if isinstance(value, (str, bytes, bool)) or value is None:
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return numeric if isfinite(numeric) else None


@dataclass(frozen=True)
class Fact:
    id: int
    point: str
    value: object
    observed_at: str
    observed: datetime
    recorded: datetime
    supersedes: int | None = None
    source_kind: str | None = None
    observed_precision: str | None = None

    @property
    def order(self) -> tuple[datetime, datetime, int]:
        return self.observed, self.recorded, self.id

    @property
    def public(self) -> dict:
        result = {"point": self.point, "value": self.value, "observed_at": self.observed_at}
        if self.observed_precision:
            result["observed_precision"] = self.observed_precision
            result = ledger.display_fact(result)
        if label := ledger.SOURCE_LABELS.get(self.source_kind):
            result.update(source_kind=self.source_kind, source_label=label)
        return result


def read_facts(
    patient: str, point: str | None = None, *, history: bool = False, relevant: frozenset | None = None,
) -> list[Fact]:
    try:
        rows = ledger.facts(patient, point=point)
        if history:
            rows = [*rows, *ledger.facts(patient, point=point, status="superseded")]
    except NotImplementedError:
        if getattr(ledger, "STUB", False):
            return []
        raise
    unique_rows = {row["id"]: row for row in rows if relevant is None or row["point"] in relevant}
    return [
        Fact(
            row["id"], row["point"], row["value"], row["observed_at"],
            timestamp(row["observed_at"]), timestamp(row.get("recorded_at") or row["observed_at"]),
            row.get("supersedes"), row.get("source_kind"), row.get("observed_precision"),
        )
        for row in unique_rows.values()
    ]


def snapshot(rows: list[Fact], as_of: datetime, omit: int | None = None) -> list[Fact]:
    visible = [fact for fact in rows if fact.id != omit and fact.observed <= as_of and fact.recorded <= as_of]
    superseded = {fact.supersedes for fact in visible if fact.supersedes is not None}
    return sorted((fact for fact in visible if fact.id not in superseded), key=lambda fact: fact.order)


def latest(rows: list[Fact], keys: tuple[str, ...]) -> Fact | None:
    return next((fact for fact in reversed(rows) if fact.point in keys), None)


def observed_value(rows: list[Fact], keys: tuple[str, ...]):
    fact = latest(rows, keys)
    return fact.value if fact else None


def observed_number(rows: list[Fact], keys: tuple[str, ...]) -> float | None:
    return number(observed_value(rows, keys))


def daily_values(rows: list[Fact], keys: tuple[str, ...], as_of: datetime, days: int) -> dict:
    values = {}
    for fact in rows:
        if fact.point in keys and 0 <= (as_of.date() - fact.observed.date()).days < days:
            value = number(fact.value)
            if value is not None:
                values[fact.observed.date()] = value
    return values
