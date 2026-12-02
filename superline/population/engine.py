"""State-conditioned event scheduling in simulated time."""
from datetime import datetime, time, timedelta

import numpy as np

from superline import clock
from .generate import CHOICES, DEPTS, LEAK_AMOUNTS, PAD_COUNTS, iso_day
from superline import wm

DAY_SECONDS = 86_400
EVENT_RATE = .5 / DAY_SECONDS
CHUNK_SIZE = 256
ICIQ_FREQ = ("从不（0分）", "约每周一次或更少（1分）", "每周两到三次（2分）", "约每天一次（3分）", "每天数次（4分）")
ICIQ_VOLUME = ("不漏尿（0分）", "少量漏尿（2分）", "少量漏尿（2分）", "中量漏尿（4分）", "大量漏尿（6分）")
EPIC_PADS = ("不使用（0分）", "1块（1分）", "2块（2分）", "3块及以上（3分）", "3块及以上（3分）")
EPIC_CONTROL = ("极好（5分）", "好（4分）", "好（4分）", "一般（3分）", "差（2分）")
PFMT_DAYS = ("0天", "1天", "2天", "3天", "7天")
PFMT_SETS = ("0组（未做）", "1组", "2组", "3组", "4组", "5组及以上")


def is_course(spec):
    """Specs stepped by `_weekly_course`; the others (`log_decay`) by `_weekly_levels`."""
    return spec.kind != "log_decay"


def drift_fields():
    """Columns `_weekly_course` moves without a transition (each course disease's primary marker). A restart keeps
    only their journaled values; the population snapshot stores those, not the drifted ones (see state_file.py)."""
    return frozenset(spec.model["marker_points"]["primary"] for spec in wm.specs.specs() if is_course(spec))


class Engine:
    def __init__(self, state, seed):
        self.state = state
        self.rng = np.random.default_rng(seed)
        # A separate stream keeps each disease's draws independent of the others' cohort sizes.
        self.course_rng = np.random.default_rng([seed, 9])
        self.cdf = np.cumsum(state.arrays["engagement"], dtype=np.float64)
        self.cursor = clock.now()
        self.week_epoch = datetime(2026, 11, 18, tzinfo=clock.TZ).date().toordinal()

    def sample(self, size):
        return self.cdf.searchsorted(self.rng.random(size) * self.cdf[-1])

    def _spec_event(self, index, roll, at, spec):
        """Ordinary events of a disease whose spec lists them (kind, share, wording)."""
        a = self.state.arrays
        emit = self.state.event
        day = at.date().toordinal()
        threshold = 0.0
        for row in spec.population["events"]:
            threshold += row["share"]
            if roll >= threshold:
                continue
            kind = row["kind"]
            if kind == "patient.medication":
                emit(index, kind, {"drug": row["drug"], "route": row["route"]}, at=at, text=row["text"],
                     internal={"checkin_day": day, "missed_since": 0},
                     beacon={"kind": "missed_checkins", "on": False} if a["missed_since"][index] else None)
            elif kind == "patient.lab":
                old = self.state.value(index, row["point"])
                value = round(float(max(0.1, (old if old is not None else 3.0) * np.exp(self.rng.normal(0, .08)))), 1)
                emit(index, kind, {"panel": row["panel"], "items": [
                    {"point": row["point"], "value": value, "unit": row["unit"]}]}, at=at, text=row["text"])
            elif kind == "patient.adverse":
                terms = row["terms"]
                emit(index, kind, {"term": terms[int(self.rng.integers(len(terms)))], "grade": 1}, at=at,
                     text=row["text"])
            return
        doctor_dept = DEPTS[a["doctor_dept"][a["doctor"][index]]]
        if (due := a["visit_due"][index]) > 0 and due <= day and roll < threshold + .25:
            emit(index, "patient.visit", {"type": "attended", "dept": doctor_dept, "date": iso_day(day)}, at=at,
                 text="完成了复诊", internal={"visit_due": day + 28, "overdue_since": 0},
                 beacon={"kind": "overdue_visit", "on": False} if a["overdue_since"][index] else None)
        else:
            emit(index, "doctor.reply", {"topic": "随访"}, at=at, text="回复了随访消息")

    def _ordinary(self, index, roll, at):
        a = self.state.arrays
        if a["live"][index] or a["dx_day"][index] > at.date().toordinal():
            return
        spec = self.state._spec(index)
        if spec is not None and spec.population.get("events"):
            self._spec_event(index, roll, at, spec)
            return
        emit = self.state.event
        day = at.date().toordinal()
        visit_date = iso_day(day)
        level = int(a["level"][index])
        surgery = 0 < a["surgery_day"][index] < day
        doctor_dept = DEPTS[a["doctor_dept"][a["doctor"][index]]]
        if a["lab_due"][index] > 0 and a["lab_due"][index] <= day:
            old = self.state.value(index, "point_409")
            value = round(float(np.clip((old if old is not None else 5.8) + self.rng.normal(0, .35), 3.0, 18.0)), 2)
            emit(index, "patient.lab", {"panel": "空腹血糖", "items": [
                {"point": "x_glucose", "value": value, "unit": "mmol/L", "flag": "high" if value >= 7 else "normal"},
            ]}, at=at, text="完成了空腹血糖检查", internal={"lab_due": 0})
        elif roll < .035 and not a["lab_due"][index]:
            emit(index, "doctor.order_lab", {"panel": "空腹血糖"}, at=at,
                 text="开具了随访检验", internal={"lab_due": day + 1})
        elif roll < .09:
            emit(index, "doctor.reply", {"topic": "随访"}, at=at, text="回复了随访消息")
        elif roll < .10:
            emit(index, "doctor.adjust", {"what": "复诊计划"}, at=at, text="调整了复诊计划",
                 internal={"visit_due": day + 28, "overdue_since": 0},
                 beacon={"kind": "overdue_visit", "on": False} if a["overdue_since"][index] else None)
        elif (due := a["visit_due"][index]) > 0 and due <= day and roll < .40:
            emit(index, "patient.visit", {"type": "attended", "dept": doctor_dept, "date": visit_date}, at=at,
                 text="完成了复诊", internal={"visit_due": day + 28, "overdue_since": 0},
                 beacon={"kind": "overdue_visit", "on": False} if a["overdue_since"][index] else None)
        elif surgery and level >= 0 and roll < .39:
            emit(index, "patient.checkin", {"point": "x_pads", "value": PAD_COUNTS[level]}, at=at,
                 text=f"记录了当天用垫 {PAD_COUNTS[level]} 片", internal={"checkin_day": day, "missed_since": 0},
                 beacon={"kind": "missed_checkins", "on": False} if a["missed_since"][index] else None)
        elif surgery and level >= 0 and roll < .57:
            emit(index, "patient.scale", {"scale": "ICIQ", "points": {
                "point_627": "是", "point_629": ICIQ_FREQ[level], "point_630": ICIQ_VOLUME[level],
                "point_631": (0, 1, 3, 5, 8)[level],
            }}, at=at, text="完成了 ICIQ 问卷")
        elif surgery and level >= 0 and roll < .69:
            emit(index, "patient.scale", {"scale": "EPIC26", "points": {
                "point_643": EPIC_PADS[level], "point_646": EPIC_CONTROL[level],
            }}, at=at, text="完成了 EPIC26 问卷")
        elif surgery and roll < .81:
            adherence = float(a["adherence"][index])
            days = min(4, int((adherence + float(self.rng.uniform(-.16, .16))) * 5))
            days = max(0, days)
            emit(index, "patient.scale", {"scale": "PFMT", "points": {
                "point_741": "是", "point_716": PFMT_DAYS[days], "point_717": PFMT_SETS[days],
            }}, at=at, text="完成了盆底肌训练记录")
        elif roll < .91 and a["drug_day"][index] > 0 and a["drug_day"][index] <= day:
            oral = [drug for drug in self.state.value(index, "point_2") if drug.endswith(("片", "胶囊"))]
            if oral:
                dose = self.state.value(index, "point_570")
                emit(index, "patient.medication", {"drug": oral[0], "route": "oral", "dose": dose}, at=at,
                     text="记录了口服用药")
                return
            # Recorded regimens without an oral formulation still receive a symptom check.
            emit(index, "patient.checkin", {"point": "x_nocturia", "value": int(self.rng.integers(0, 4))}, at=at,
                 text="记录了夜间起夜次数", internal={"checkin_day": day, "missed_since": 0},
                 beacon={"kind": "missed_checkins", "on": False} if a["missed_since"][index] else None)
        elif roll < .97 and (terms := self.state.value(index, "point_215")):
            emit(index, "patient.adverse", {"term": terms[0], "grade": 1}, at=at, text="记录了随访症状")
        else:
            emit(index, "patient.checkin", {"point": "x_nocturia", "value": int(self.rng.integers(0, 4))}, at=at,
                 text="记录了夜间起夜次数", internal={"checkin_day": day, "missed_since": 0},
                 beacon={"kind": "missed_checkins", "on": False} if a["missed_since"][index] else None)

    def ordinary(self, indexes, rolls, times):
        for index, roll, at in zip(indexes, rolls, times):
            self._ordinary(int(index), roll, at)

    def daily(self, at):
        a = self.state.arrays
        day = at.date().toordinal()
        available = ~a["live"] & (a["dx_day"] <= day)
        missed = np.flatnonzero(available & (a["engagement"] >= 1) & (a["checkin_day"] > 0)
                                & (day - a["checkin_day"] >= 5) & (a["missed_since"] == 0))
        overdue = np.flatnonzero(available & (a["visit_due"] > 0) & (a["visit_due"] < day)
                                 & (a["overdue_since"] == 0))
        injections = np.flatnonzero(available & (a["injection_next"] > 0) & (a["injection_next"] <= day))
        for start in range(0, len(missed), CHUNK_SIZE):
            with self.state.transaction():
                for i in missed[start:start + CHUNK_SIZE]:
                    self.state.event(int(i), "patient.checkin", {"point": "x_note", "value": "随访打卡待补"},
                                     at=at, text="已连续五天没有打卡", values={}, internal={"missed_since": day},
                                     beacon={"kind": "missed_checkins", "on": True})
            yield
        for start in range(0, len(overdue), CHUNK_SIZE):
            with self.state.transaction():
                for i in overdue[start:start + CHUNK_SIZE]:
                    dept = DEPTS[a["doctor_dept"][a["doctor"][i]]]
                    self.state.event(int(i), "patient.visit", {"type": "missed", "dept": dept, "date": iso_day(a["visit_due"][i])},
                                     at=at, text="超过了计划复诊日期", internal={"overdue_since": day},
                                     beacon={"kind": "overdue_visit", "on": True})
            yield
        for start in range(0, len(injections), CHUNK_SIZE):
            with self.state.transaction():
                for i in injections[start:start + CHUNK_SIZE]:
                    drug = CHOICES["point_2"].options[a["injection_drug"][i]]
                    cycle = int(a["injection_cycle"][i])
                    next_day = int(a["injection_next"][i]) + (1 + (day - int(a["injection_next"][i])) // cycle) * cycle
                    self.state.event(int(i), "patient.medication",
                                     {"drug": drug, "route": "injection", "dose": self.state.value(int(i), "point_570")},
                                     at=at, text="记录了周期用药", internal={"injection_next": next_day})
            yield
        if (day - self.week_epoch) % 7 == 0:
            yield from self.weekly(at)

    def weekly(self, at):
        a = self.state.arrays
        for spec in wm.specs.specs():
            if is_course(spec):
                yield from self._weekly_course(at, spec)
            else:
                yield from self._weekly_levels(at, spec)

    def _weekly_course(self, at, spec):
        """Each member moves by the spec's weekly hazards; the marker drifts by state without an event."""
        a = self.state.arrays
        day = at.date().toordinal()
        field = spec.state_field
        indices = np.flatnonzero(~a["live"] & (a["disease"] == spec.code) & (a[field] >= 0) & (a["tx_day"] > 0))
        if not len(indices):
            return
        weeks_on = (day - a["tx_day"][indices]) / 7
        old = a[field][indices]
        new = wm.population_step(spec, old, weeks_on, self.course_rng)
        marker = spec.model["marker_points"]["primary"]
        rule = spec.model["marker"]
        progression = spec.state_index("progression")
        drift = np.where(new == progression, np.log(2) / rule["progression_doubling_weeks"]["median"], 0.0)
        values = a[marker][indices].astype(np.float64)
        moved = np.isfinite(values)
        # Not journaled: `drift_fields` names this column so the snapshot keeps its journaled value instead.
        a[marker][indices[moved]] = np.maximum(0.1, values[moved] * np.exp(
            drift[moved] + rule["noise_sigma"] * self.course_rng.standard_normal(np.count_nonzero(moved)))).astype(np.float32)
        changed = new != old
        moves = list(zip(indices[changed], new[changed]))
        words = {i: state["zh"] for i, state in enumerate(spec.states)}
        for start in range(0, len(moves), CHUNK_SIZE):
            with self.state.transaction():
                for i, state in moves[start:start + CHUNK_SIZE]:
                    self.state.event(int(i), "patient.state", {"disease": spec.id, "state": spec.states[state]["id"]},
                                     at=at, text=f"病情评估为{words[int(state)]}", values={},
                                     internal={field: int(state)})
            yield

    def _weekly_levels(self, at, spec):
        a = self.state.arrays
        indices = np.flatnonzero(~a["live"] & (a["disease"] == spec.code) & (a["level"] >= 0)
                                 & (a["surgery_day"] > 0) & (a["surgery_day"] < at.date().toordinal()))
        new = wm.transition(spec).step(a["level"][indices], a["k_recovery"][indices], a["adherence"][indices], self.rng)
        moved = new != a["level"][indices]
        moves = list(zip(indices[moved], new[moved]))
        for start in range(0, len(moves), CHUNK_SIZE):
            with self.state.transaction():
                for i, level in moves[start:start + CHUNK_SIZE]:
                    self.state.event(int(i), "patient.level", {}, at=at, text="尿控档位有变化",
                                     values={"x_pads": PAD_COUNTS[level], "x_leak_g": LEAK_AMOUNTS[level]})
            yield

    def batches(self, start, end):
        # A Poisson process can be sampled by drawing each span's count, then sorting uniform
        # event times. Weighted patient assignment splits it into independent patient processes.
        while start < end:
            midnight = datetime.combine(start.date() + timedelta(days=1), time(), tzinfo=start.tzinfo)
            stop = min(end, midnight)
            seconds = (stop - start).total_seconds()
            count = self.rng.poisson(seconds * EVENT_RATE * self.cdf[-1])
            indexes = self.sample(count)
            offsets = np.sort(self.rng.random(count)) * seconds
            rolls = self.rng.random(count)
            for offset in range(0, count, CHUNK_SIZE):
                part = slice(offset, offset + CHUNK_SIZE)
                times = (start + timedelta(seconds=float(t)) for t in offsets[part])
                with self.state.transaction():
                    self.ordinary(indexes[part], rolls[part], times)
                yield
            if stop == midnight:
                yield from self.daily(midnight)
            start = stop

    def span(self, start, end):
        for _ in self.batches(start, end):
            pass
        self.cursor = end
