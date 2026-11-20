"""Request validation, ledger snapshots and the inputs to the placeholder model."""

from dataclasses import dataclass
from datetime import datetime, time
from math import exp, isfinite, log
from statistics import fmean

from superline import clock, ids, ledger, points, population

PAD_POINTS = ("x_pads", "point_639")
LEAK_POINTS = ("x_leak_g", "point_637")
DRIVER_POINTS = frozenset((*PAD_POINTS, *LEAK_POINTS, "x_pfmt_sets", "x_age", "point_182"))
PADS_BY_LEVEL = (0.0, 1.0, 2.0, 3.5, 5.0)


class RequestError(ValueError):
    """Invalid world-model request."""


def patient_id(req: dict) -> str:
    patient = req.get("patient")
    if (
        not isinstance(patient, str) or not ids.PATIENT_RE.fullmatch(patient)
        or not 1 <= ids.patient_num(patient) <= 400_000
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

    @property
    def order(self) -> tuple[datetime, datetime, int]:
        return self.observed, self.recorded, self.id

    @property
    def public(self) -> dict:
        result = {"point": self.point, "value": self.value, "observed_at": self.observed_at}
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
            row.get("supersedes"), row.get("source_kind"),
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


def weeks_since_surgery(data: dict) -> float | None:
    weeks = number(data.get("weeks_since_surgery"))
    if weeks is not None:
        return max(0.0, weeks)
    months = number(data.get("months_since_surgery"))
    return max(0.0, months * 365.25 / 84) if months is not None else None


def population_measure(data: dict, names: tuple[str, ...]) -> float | None:
    point_values = data.get("points") or data.get("values") or {}
    for name in names:
        value = number(data.get(name, point_values.get(name)))
        if value is not None:
            return value
    return None


def population_level(data: dict) -> int | None:
    level = number(data.get("level"))
    if level in range(5):
        return int(level)
    return points.continence_level(
        population_measure(data, ("pads", *PAD_POINTS)),
        population_measure(data, ("leak_g", *LEAK_POINTS)),
    )


@dataclass(frozen=True)
class Inputs:
    week: float | None
    level: int | None
    pads: float | None
    k: float
    adherence: float
    sets: float
    leak_fact: Fact | None = None

    @property
    def start(self) -> dict:
        result = {
            "week": int(self.week) if self.week is not None else 0,
            "level": self.level,
            "pads": round(self.pads, 1) if self.pads is not None else None,
        }
        if self.leak_fact and self.leak_fact.source_kind in ledger.SOURCE_LABELS:
            result["lab_input"] = self.leak_fact.public
        return result


def personal_recovery(rows: list[Fact], as_of: datetime, week: float | None, age: float | None) -> tuple[float, float, float]:
    recent_pads = daily_values(rows, PAD_POINTS, as_of, 30)
    recent_sets = daily_values(rows, ("x_pfmt_sets",), as_of, 30)
    sets = sum(v for d, v in recent_sets.items() if (as_of.date() - d).days < 7) / 7
    adherence = min(1.0, sets / 3)

    # Shrink the recent log pad trend toward a prior that slows with age and time since surgery.
    prior = 0.10 * exp(-0.012 * ((age if age is not None else 65) - 65)) / (1 + 0.025 * (week or 0))
    if len(recent_pads) < 2:
        return prior, adherence, sets

    days = [(d - as_of.date()).days for d in recent_pads]
    log_pads = [log(max(0.0, pads) + 0.25) for pads in recent_pads.values()]
    mean_day = fmean(days)
    centered = [day - mean_day for day in days]
    slope = sum(t * y for t, y in zip(centered, log_pads)) / sum(t * t for t in centered)
    past_adherence = min(1.0, sum(recent_sets.values()) / (30 * 3))
    # Remove the modeled contribution of training before applying a future scenario.
    trend = max(0.0, -7 * slope) / (0.6 + 0.45 * past_adherence)
    return min(0.25, max(0.028, 0.65 * prior + 0.35 * trend)), adherence, sets


def derive_inputs(patient: str, rows: list[Fact], as_of: datetime, data: dict, *, current: bool = True) -> Inputs:
    pad_count = observed_number(rows, PAD_POINTS)
    leak = observed_number(rows, LEAK_POINTS)
    has_ledger_measurement = pad_count is not None or leak is not None
    surgery = latest(rows, ("point_182",))
    week = (as_of.date() - surgery.observed.date()).days / 7 if surgery else None

    if patient == ids.ZHOU:
        age = observed_number(rows, ("x_age",))
        if age is None:
            age = number(data.get("age"))
        k, adherence, sets = personal_recovery(rows, as_of, week, age)
        recent = list(daily_values(rows, PAD_POINTS, as_of, 7).values())
        if recent:
            weights = [0.75 ** i for i in reversed(range(len(recent)))]
            expected = sum(w * value for w, value in zip(weights, recent)) / sum(weights)
        else:
            expected = pad_count
    else:
        k_from_population = number(data.get("k_recovery"))
        adh_from_population = number(data.get("adherence"))
        k = max(0.0, k_from_population) if k_from_population is not None else 0.07
        adherence = min(1.0, max(0.0, adh_from_population)) if adh_from_population is not None else 0.0
        sets = 3 * adherence
        if week is None and current:
            week = weeks_since_surgery(data)
        if current:
            if pad_count is None:
                pad_count = population_measure(data, ("pads", *PAD_POINTS))
            if leak is None:
                leak = population_measure(data, ("leak_g", *LEAK_POINTS))
        expected = pad_count

    level = points.continence_level(pad_count, leak)
    if not has_ledger_measurement and current and patient != ids.ZHOU:
        level = population_level(data)
    if expected is None and level is not None:
        expected = PADS_BY_LEVEL[level]
    if expected is not None:
        expected = max(0.0, expected)
    return Inputs(week, level, expected, k, adherence, sets, latest(rows, LEAK_POINTS))


def current_inputs(patient: str, now: datetime) -> Inputs:
    rows = snapshot(read_facts(patient, relevant=DRIVER_POINTS), now)
    return derive_inputs(patient, rows, now, population.state_of(patient))
