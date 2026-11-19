"""Mutable population state, replay journal and event application."""
import json
from contextlib import contextmanager
from datetime import datetime
from functools import cached_property
from threading import RLock

import numpy as np

from superline import bus, clock, db, ids, points
from .counters import Counters, MOMENTS
from .generate import (CHOICES, CURRENT, DEPTS, NUMERIC, OPTIONS, REGIMENS, STAGES, TITLES,
                       array_day, bit_position, cohort_facts, iso_day, number, refresh_traits, scaled,
                       training_days)
from .stream import Stream

BEACONS = {"glucose_high": "glucose_since", "missed_checkins": "missed_since", "overdue_visit": "overdue_since"}
TRAITS = frozenset(f"point_{n}" for n in (3, 141, 147, 156, 158, 160, 162, 182, 567))
PAD_GRADES = ("正常<2g", "轻度2~10g", "中度 10~50g", "重度>50g")
BEACON_TEXT = {"glucose_high": "空腹血糖提醒", "missed_checkins": "随访打卡提醒", "overdue_visit": "复诊提醒"}


def read_event_values(data):
    values = dict(data.get("points") or {})
    for item in data.get("items") or ():
        if "point" in item and "value" in item:
            values[item["point"]] = item["value"]
    fact = data.get("fact") or data
    if "point" in fact and "value" in fact:
        values[fact["point"]] = fact["value"]
    return values


def _level_slot(value):
    return 5 if value is None else value


class Population:
    def __init__(self, arrays, conn, seed=20261118):
        from .engine import Engine

        self.arrays = arrays
        self.conn = conn
        self.n = len(arrays["level"])
        self.doctors = len(arrays["doctor_dept"])
        self.lock = RLock()
        self._journal = None
        self.external_revision = 0
        self._observed = {}
        self._text = {}
        from .layout import baseline_counts

        self.layout_counts = baseline_counts(arrays, array_day("2026-11-18"))
        baseline_days = np.array([
            array_day(facts["point_409"][-1]["observed_at"]) if "point_409" in facts else 0
            for facts in cohort_facts()
        ])
        high = arrays["baseline_glucose"] >= 7
        arrays["glucose_since"][high] = baseline_days[arrays["template"][high]] + arrays["date_shift"][high]
        self._restore()
        self.counters = Counters(arrays)
        self.stream = Stream(self)
        self.unsubscribe = bus.subscribe(self.stream.receive)
        self.engine = Engine(self, seed)

    def close(self):
        self.unsubscribe()

    @cached_property
    def detail_patient_ids(self):
        return tuple(row[0] for row in self.conn.execute(
            "SELECT DISTINCT patient FROM facts WHERE source_kind='sim' "
            "AND source_ref='population.detail' ORDER BY patient"
        ))

    def index(self, patient):
        index = ids.patient_num(patient) - 1
        if not 0 <= index < self.n:
            raise ValueError("Patient outside the population.")
        return index

    def _restore(self):
        self.conn.execute("CREATE INDEX IF NOT EXISTS population_transition_event ON transitions(event_id)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS population_transition_history ON transitions(patient, field)")
        for row in self.conn.execute("SELECT patient, field, new FROM transitions ORDER BY rowid"):
            try:
                index = self.index(row["patient"])
            except ValueError:
                continue
            self._write(index, row["field"], json.loads(row["new"]))
        refresh_traits(self.arrays, slice(None))
        bus.restore(self.conn)

    def _read(self, i, field):
        if field.startswith("@observed:"):
            return self._observed.get((i, field[10:]))
        if field.startswith("ever:"):
            key, word = field.rsplit(":", 1)
            return int(self.arrays[key][int(word), i])
        if field not in self.arrays:
            return self._text.get((i, field))
        column = self.arrays[field]
        if column.ndim == 2:
            return [int(word) for word in column[:, i]]
        value = column[i]
        if field in NUMERIC:
            return number(value)
        if column.dtype.kind == "f":
            return float(value)
        return value.item()

    def _write(self, i, field, value):
        if field == "@external":
            return
        if field.startswith("@observed:"):
            self._observed[i, field[10:]] = value
        elif field.startswith("ever:"):
            key, word = field.rsplit(":", 1)
            self.arrays[key][int(word), i] = value
        elif field not in self.arrays:
            self._text[i, field] = value
        elif self.arrays[field].ndim == 2:
            self.arrays[field][:, i] = value
        else:
            self.arrays[field][i] = np.nan if value is None else value

    @contextmanager
    def transaction(self):
        with self.lock:
            if self._journal is not None:
                yield
                return
            self._journal = []
            self._events = []
            self._event_changes = []
            self._annotations = []
            try:
                yield
                # Facts from S1 have already committed before reaching this callback.
                if self._journal:
                    with db.tx(self.conn):
                        self.conn.executemany(
                            "INSERT INTO transitions(event_id, patient, field, old, new, sim_time) VALUES (?, ?, ?, ?, ?, ?)",
                            ((e, p, f, json.dumps(old, ensure_ascii=False), json.dumps(new, ensure_ascii=False), t)
                             for e, _, p, f, old, new, t in self._journal),
                        )
            except BaseException:
                for _, i, _, field, previous, _, _ in reversed(self._journal):
                    self._write(i, field, previous)
                refresh_traits(self.arrays, slice(None))
                self.counters = Counters(self.arrays)
                raise
            else:
                for counts, current, fields, flow in self._event_changes:
                    for key, delta in counts.items():
                        self.stream.counts[key].update(delta)
                    for key, delta in current.items():
                        self.stream.current[key].update(delta)
                    self.stream.fields.update(fields)
                    if flow:
                        self.stream.flows[flow] += 1
                for original, result in self._annotations:
                    original.update(result)
                    for recorded in reversed(bus.recent(2000)):
                        if recorded["id"] == original["id"]:
                            if recorded is not original:
                                recorded.update(result)
                            break
                for event in self._events:
                    bus.publish(event)
            finally:
                self._journal = None
                self._events = None
                self._event_changes = None
                self._annotations = None

    def _assign(self, i, event, field, value):
        old = self._read(i, field)
        if old == value:
            return old, False
        self._write(i, field, value)
        self._journal.append((event["id"], i, ids.patient(i + 1), field, old, value, event["sim_time"]))
        return old, True

    def value(self, i, key):
        value = self._read(i, key)
        if key not in CHOICES:
            return value
        options = CHOICES[key].options
        if CHOICES[key].multiple:
            return [opt for code, opt in enumerate(options) if value[code // 64] & (1 << (code % 64))]
        return options[value] if value >= 0 else None

    def _latest(self, i, key, stamp):
        old = self._observed.get((i, key))
        if old is None and i < 100:
            source = cohort_facts()[i]
            aliases = {"x_pads": "point_639", "x_leak_g": "point_637", "x_glucose": "point_409"}
            history = source.get(key) or source.get(aliases.get(key))
            old = history[-1]["observed_at"] if history else None
        return old is None or stamp >= old or stamp[:10] == old[:10] and len(stamp) == 10

    def _point(self, i, event, key, value, stamp, counts, current, fields):
        latest = stamp is None or self._latest(i, key, stamp)
        if stamp is not None and latest:
            self._assign(i, event, f"@observed:{key}", stamp)
        if key in CHOICES:
            selected = value if isinstance(value, list) else [value]
            codes = [OPTIONS[key][option] for option in selected]
            bits = [0] * self.arrays[f"ever:{key}"].shape[0]
            words = self.arrays[f"ever:{key}"][:, i]
            had_value = bool(np.any(words))
            for option, code in zip(selected, codes):
                word, mask = bit_position(code)
                bits[word] |= mask
                old = int(words[word])
                if not old & mask:
                    self._assign(i, event, f"ever:{key}:{word}", old | mask)
                    self.counters.options[key][option] += 1
                    counts.setdefault(key, {})[option] = 1
                    if not had_value:
                        self.counters.fields[key] += 1
                        fields[key] = 1
                        had_value = True
            if not latest:
                return
            old, changed = self._assign(i, event, key, bits if CHOICES[key].multiple else codes[-1])
            if changed and key in CURRENT:
                changes = {selected[-1]: 1}
                if old >= 0:
                    changes[CHOICES[key].options[old]] = -1
                self.counters.current[key].update(changes)
                current[key] = changes
            return
        if not latest:
            return
        if key in NUMERIC:
            value = number(np.float32(value))
        old, changed = self._assign(i, event, key, value)
        if changed and key in self.counters.moments:
            new_scaled, old_scaled = scaled(value or 0), scaled(old or 0)
            delta = {"sum": new_scaled - old_scaled, "sumsq": new_scaled ** 2 - old_scaled ** 2,
                     "n": int(value is not None) - int(old is not None)}
            self.counters.moments[key].update(delta)
            counts[key] = delta

    def level_counts(self):
        result = self.counters.levels
        return result[:] if result[5] else result[:5]

    def _derive_values(self, i, values):
        values = dict(values)
        for extension, field in (("x_pads", "point_639"), ("x_glucose", "point_409"), ("x_leak_g", "point_637")):
            if field in values:
                values.setdefault(extension, values[field])
            if extension in values:
                values.setdefault(field, values[extension])
        if "point_637" in values:
            leak = values["point_637"]
            grade = 0 if leak < 2 else 1 if leak <= 10 else 2 if leak <= 50 else 3
            values.setdefault("point_638", PAD_GRADES[grade])
            before = values.get("point_635", self.value(i, "point_635"))
            if before is not None:
                values.setdefault("point_636", before + leak)
        return values

    def _apply(self, i, event, values, internal, *, stamp=None, already_published=False):
        if "id" not in event:
            event["id"] = bus.reserve_id()
        event.setdefault("sim_time", clock.iso())
        counts, current, fields = {}, {}, {}
        values = self._derive_values(i, values)
        for key, value in values.items():
            self._point(i, event, key, value, stamp, counts, current, fields)
        if values.keys() & TRAITS:
            refresh_traits(self.arrays, i)
        if "point_716" in current:
            days = int(training_days(self.arrays["point_716"][i]))
            self._assign(i, event, "adherence", float(np.float32(np.clip((days + 1) / 8 + .10, 0, 1))))
        for key, value in internal.items():
            self._assign(i, event, key, value)

        flow = None
        if "x_pads" in values or "x_leak_g" in values:
            new = points.continence_level(self.value(i, "x_pads"), self.value(i, "x_leak_g"))
            old, changed = self._assign(i, event, "level", -1 if new is None else new)
            if changed:
                old = None if old < 0 else old
                event["level"] = {"from": old, "to": new}
                flow = _level_slot(old), _level_slot(new)
                self.counters.levels[flow[0]] -= 1
                self.counters.levels[flow[1]] += 1
        if values.keys() & {"x_glucose", "point_3"}:
            glucose = self.value(i, "x_glucose")
            if glucose is None:
                glucose = self.value(i, "point_409")
            baseline = self._read(i, "baseline_glucose")
            high = glucose is not None and (glucose >= 7 or self.arrays["regimen"][i] == 2
                                             and np.isfinite(baseline) and glucose - baseline >= 1.5 - 1e-6)
            if bool(self._read(i, "glucose_since")) != bool(high):
                day = array_day(event["sim_time"])
                self._assign(i, event, "glucose_since", day if high else 0)
                event["beacon"] = {"kind": "glucose_high", "on": bool(high)}

        event["counts"] = [
            {"point": key, **{m: delta[m] / divisor if divisor != 1 else delta[m]
                              for m, divisor in MOMENTS.items()}}
            for key, delta in counts.items() if key in self.counters.moments
        ] + [
            {"point": key, "option": opt, "delta": delta}
            for key, options in counts.items() if key not in self.counters.moments for opt, delta in options.items()
        ]
        self._event_changes.append((counts, current, fields, flow))
        if not already_published:
            self._events.append(event)
        return event

    def event(self, i, kind, data, *, at=None, text=None, internal=None, values=None, beacon=None):
        patient, doctor = ids.patient(i + 1), ids.doctor(int(self.arrays["doctor"][i]) + 1)
        patient_actor = {"type": "patient", "id": patient}
        doctor_actor = {"type": "doctor", "id": doctor}
        is_doctor = kind.startswith("doctor.")
        event = {"kind": kind, "source": "sim", "actor": doctor_actor if is_doctor else patient_actor,
                 "target": patient_actor if is_doctor else doctor_actor, "data": data,
                 "text": f"{doctor if is_doctor else patient} {text or '更新了随访记录'}"}
        if at:
            event["sim_time"] = clock.iso(at) if isinstance(at, datetime) else at
        if beacon:
            event["beacon"] = beacon
        with self.transaction():
            if self.arrays["live"][i]:
                return None
            return self._apply(i, event, read_event_values(data) if values is None else values, internal or {})

    def apply_external(self, event):
        """Return True once a live event has been journaled and published."""
        actor, target = event.get("actor") or {}, event.get("target") or {}
        patient = actor.get("id") if actor.get("type") == "patient" else target.get("id")
        try:
            i = self.index(patient or "")
        except ValueError:
            return
        data = event.get("data") or {}
        values = {key: value for key, value in read_event_values(data).items()
                  if key in points.ALL and points.ALL[key].check(value) is None
                  and (points.ALL[key].kind != "number" or np.isfinite(value) and abs(value) <= 1_000_000)
                  and value != []}
        existing = "id" in event and "wall_ms" in event
        with self.transaction():
            if not self.arrays["live"][i]:
                return False
            if "id" in event and self.conn.execute(
                "SELECT 1 FROM transitions WHERE event_id=? AND field='@external'", (event["id"],)
            ).fetchone():
                return True
            original = event
            event = event.copy() if existing else event
            event.pop("level", None)  # Calculate migration against the star-map state.
            event.setdefault("source", "app")
            event.setdefault("sim_time", clock.iso())
            mark = data.get("observed_at") or (data.get("fact") or {}).get("observed_at") or event["sim_time"]
            day = array_day(mark)
            internal = {}
            kind = event.get("kind")
            if kind == "patient.checkin" and day >= self.arrays["checkin_day"][i]:
                internal["checkin_day"] = day
                if self.arrays["missed_since"][i]:
                    internal["missed_since"] = 0
                    event["beacon"] = {"kind": "missed_checkins", "on": False}
            if kind == "patient.visit":
                visit = data.get("type")
                if visit == "attended":
                    internal.update(visit_due=day + 28, overdue_since=0)
                    if self.arrays["overdue_since"][i]:
                        event["beacon"] = {"kind": "overdue_visit", "on": False}
                elif visit == "booked" and data.get("date"):
                    internal["visit_due"] = array_day(data["date"])
            result = self._apply(i, event, values, internal, stamp=mark, already_published=existing)
            self._journal.append((result["id"], i, patient, "@external", None, True, result["sim_time"]))
            self.external_revision += 1
            if existing:
                self._annotations.append((original, result))
        return True

    def mark_live(self, patient):
        i = self.index(patient)
        with self.transaction():
            if not self.arrays["live"][i]:
                event = {"id": bus.reserve_id(), "sim_time": clock.iso()}
                self._assign(i, event, "live", True)

    def restore_patient(self, patient, changes):
        """Restore pre-journal values after the patient reset transaction commits."""
        with self.lock:
            index = self.index(patient)
            for field, old in changes:
                self._write(index, field, json.loads(old))
            refresh_traits(self.arrays, index)
            self.counters = Counters(self.arrays)
            self.stream.invalidate()
            self.external_revision += 1

    def state_of(self, patient):
        i = self.index(patient)
        a = self.arrays
        fields = {key: self.value(i, key) for key in (*CHOICES, *NUMERIC)}
        fields.update({key: val for (index, key), val in self._text.items() if index == i and val is not None})
        stage, regimen, ecog, level = (int(a[key][i]) for key in ("stage", "regimen", "ecog", "level"))
        surgery = int(a["surgery_day"][i])
        return {
            "patient": patient, "points": {k: v for k, v in fields.items() if v is not None and v != []},
            "level": level if level >= 0 else None, "stage": STAGES[stage] if stage >= 0 else None,
            "regimen": REGIMENS[regimen] if regimen >= 0 else None, "ecog": ecog if ecog >= 0 else None,
            "metastatic": bool(a["metastatic"][i]) if a["metastatic"][i] >= 0 else None, "age": int(a["age"][i]),
            "months_since_surgery": max(0, (clock.today().toordinal() - surgery) / 30.4375) if surgery else None,
            "diagnosed_at": iso_day(a["dx_day"][i]), "surgery_at": iso_day(surgery), "drug_started_at": iso_day(a["drug_day"][i]),
            "live": bool(a["live"][i]), "doctor": ids.doctor(int(a["doctor"][i]) + 1),
            **{key: self._read(i, key) for key in ("k_recovery", "adherence", "engagement")},
        }

    def doctor(self, i):
        a = self.arrays
        d = int(a["doctor"][i])
        return {"id": ids.doctor(d + 1), "dept": DEPTS[a["doctor_dept"][d]],
                "title": TITLES[a["doctor_title"][d]], "n_patients": int(a["doctor_load"][d])}

    def beacons(self, i=None, limit=None):
        a = self.arrays
        result = []
        for kind, key in BEACONS.items():
            stamp = a[key]
            indexes = np.flatnonzero(stamp) if i is None else [i] if stamp[i] else []
            if limit is not None and len(indexes) > limit:
                order = np.lexsort((indexes, -stamp[indexes]))[:limit]
                indexes = indexes[order]
            result.extend({"patient": ids.patient(int(index) + 1), "kind": kind, "since": iso_day(stamp[index])}
                          for index in indexes)
        result.sort(key=lambda row: (row["since"], row["patient"], row["kind"]), reverse=True)
        return result[:limit]

    def portrait(self):
        with self.lock:
            return self._portrait()

    def _portrait(self):
        now = clock.iso()
        return {**self.counters.portrait(self.arrays, now), "counts": self.counters.counts(),
                "field_counts": dict(self.counters.fields),
                "current": {key: dict(values) for key, values in self.counters.current.items()},
                "server_time": now, "today": now[:10]}

    def snapshot(self):
        with self.lock:
            return self._snapshot()

    def _snapshot(self):
        self.stream.seal()
        portrait = self._portrait()
        now = portrait["server_time"]
        return {
            "seq": self.stream.seq, "sim_time": now, "rate": clock.rate(), "server_time": now, "today": now[:10],
            "portrait": {key: portrait[key] for key in ("updatedAt", "totalPatients", "distributions", "numericStats")},
            **{key: portrait[key] for key in ("counts", "field_counts", "current")},
            "levels": self.level_counts(), "totals": self.stream.totals(), "beacons": self.beacons(),
            "recent_events": bus.recent(100),
        }
