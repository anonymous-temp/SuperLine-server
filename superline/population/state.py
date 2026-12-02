"""Mutable population state, replay journal and event application."""
import json
import time
from contextlib import contextmanager
from datetime import datetime
from functools import cached_property
from threading import RLock

import numpy as np

from superline import bus, clock, db, ids, points
from . import state_file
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
    def __init__(self, arrays, conn, seed=20261118, snapshots=None):
        from .engine import Engine

        self.arrays = arrays
        self.conn = conn
        self.n = len(arrays["level"])
        self.doctors = len(arrays["doctor_dept"])
        self.seed = seed
        self.lock = RLock()
        self._journal = None
        self.external_revision = 0
        self._observed = {}
        self._text = {}
        self.placed = {}
        # Snapshot bookkeeping (see state_file.py): columns some transition has written, patients whose live state is
        # not their replay image, and the journaled values of columns the engine moves without a transition.
        self.snapshots = snapshots
        self._touched = set()
        self._dirty = set()
        self._journaled = {}
        self._snapshot_key = None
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
        self.place_ledgered()
        self.counters = Counters(arrays)
        self.rebuild_groups()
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

    def index_or_none(self, patient):
        try:
            return self.index(patient)
        except ValueError:
            return None

    def is_live(self, patient):
        index = self.index_or_none(patient) if isinstance(patient, str) and ids.PATIENT_RE.match(patient) else None
        return bool(self.arrays["live"][index]) if index is not None else patient in self.placed

    def place_ledgered(self):
        """Place every patient with his own (non-simulated) ledger facts, from those facts."""
        rows = self.conn.execute("SELECT DISTINCT patient FROM facts WHERE status='active' AND source_kind != 'sim'")
        for (patient,) in rows.fetchall():
            if isinstance(patient, str) and ids.PATIENT_RE.match(patient):
                self.place(patient, refresh_counts=False)

    def place(self, patient, now=None, *, refresh_counts=True):
        """Derive a patient's disease and state from his ledger and put him in the population.

        A cohort member's row is overwritten and becomes live; a real patient outside the cohort is kept as an
        overlay star beside it. Returns the disease spec, or None when the ledger names no disease."""
        from superline.wm import _service

        now = now or _service.model_time(patient)
        index = self.index_or_none(patient)
        data = self.state_of(patient) if index is not None else self.placed.get(patient, {})
        spec, inputs, rows, _, _ = _service.context(patient, now, data=data)
        if spec is None or inputs is None:
            return None
        a = self.arrays
        weeks = inputs.week
        age = next((float(f.value) for f in reversed(rows) if f.point == "x_age"
                    and isinstance(f.value, (int, float))), None)
        with self.lock:
            if index is None:
                doctor = self._doctor_for(spec, patient)
                self.placed[patient] = {
                    "patient": patient, "disease": spec.id, "dstate": inputs.level, "level": inputs.level
                    if spec.state_field == "level" else None, "weeks_on": weeks, "age": age,
                    "x_cea": getattr(inputs, "marker", None), "doctor_index": doctor,
                }
                self.external_revision += 1
                return spec
            event = {"id": bus.reserve_id(), "sim_time": clock.iso(now)}
            with self.transaction():
                changes = {"disease": spec.code, "live": True}
                if spec.state_field != "level":
                    changes[spec.state_field] = -1 if inputs.level is None else inputs.level
                    changes["level"] = -1
                    if weeks is not None:
                        changes["tx_day"] = now.date().toordinal() - int(round(weeks * 7))
                    if getattr(inputs, "marker", None) is not None:
                        changes[spec.model["marker_points"]["primary"]] = float(np.float32(inputs.marker))
                    if a["doctor_dept"][a["doctor"][index]] != DEPTS.index(spec.population["doctor_dept"]):
                        changes["doctor"] = self._doctor_for(spec, patient)
                if age is not None:
                    changes["age"] = int(age)
                for field, value in changes.items():
                    self._assign(index, event, field, value)
            if refresh_counts:
                self.counters = Counters(self.arrays)
                if hasattr(self, "group_counts"):
                    self.rebuild_groups()
            self.external_revision += 1
        return spec

    def _spec(self, i):
        from superline.wm import specs
        return specs.by_code(int(self.arrays["disease"][i]))

    def _restate(self, i, patient, event):
        """After a live fact, re-derive a non-level disease state from the patient's ledger."""
        from superline.wm import _service

        spec = self._spec(i)
        _, inputs, *_ = _service.context(patient, _service.model_time(patient), data=self.state_of(patient))
        if inputs is None:
            return
        before = self.group_of(i)
        self._assign(i, event, spec.state_field, -1 if inputs.level is None else inputs.level)
        if getattr(inputs, "marker", None) is not None:
            self._assign(i, event, spec.model["marker_points"]["primary"], float(np.float32(inputs.marker)))
        after = self.group_of(i)
        if before != after:
            self._event_changes.append(({}, {}, {}, None, (before, after)))

    def group_of(self, i):
        from .layout import groups
        return int(groups(self.arrays, "disease", index=i))

    def rebuild_groups(self):
        from .layout import MODES, groups
        self.group_counts = np.bincount(groups(self.arrays, "disease"), minlength=len(MODES["disease"])).tolist()

    def _doctor_for(self, spec, patient):
        a = self.arrays
        dept = DEPTS.index(spec.population["doctor_dept"]) if "doctor_dept" in spec.population else None
        candidates = np.flatnonzero(a["doctor_dept"] == dept) if dept is not None else np.arange(self.doctors)
        if not len(candidates):
            candidates = np.arange(self.doctors)
        return int(candidates[ids.patient_num(patient) % len(candidates)])

    def _restore(self):
        from .engine import drift_fields

        began = time.perf_counter()
        self.conn.execute("CREATE INDEX IF NOT EXISTS population_transition_event ON transitions(event_id)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS population_transition_history ON transitions(patient, field)")
        state_file.prepare(self.conn)
        self._db_file = self.conn.execute("PRAGMA database_list").fetchone()[2]
        # Read before any transition so a purge during the start is later counted as one after it.
        self._start_purge_seq = state_file.purge_seq(self.conn)
        restored, reason = None, "snapshots off"
        if self.snapshots is not None:
            try:
                plan = self._check_snapshot()
            except state_file.Unusable as exc:
                reason = str(exc)
            except Exception as exc:  # A file that parses but makes no sense is a reason to replay, not to stop.
                reason = f"unusable ({type(exc).__name__}: {exc})"
            else:
                restored = self._apply_snapshot(*plan)
        if restored is None:
            # Transitions carry absolute replacement values. Only the last assignment per field is needed
            # for recovery. Replay these in row order because some historical fields address a single array word.
            restored = {"path": "replay", "reason": reason, "rows": self._replay(
                "SELECT patient, field, new FROM transitions WHERE rowid IN "
                "(SELECT max(rowid) FROM transitions GROUP BY patient, field) ORDER BY rowid")}
        refresh_traits(self.arrays, slice(None))
        bus.restore(self.conn)
        self._journaled = {key: self.arrays[key].copy() for key in drift_fields()
                           if key in self.arrays and self.arrays[key].ndim == 1}
        self.restored = {**restored, "restore_seconds": round(time.perf_counter() - began, 3)}

    def _replay(self, sql, params=()):
        rows = 0
        for row in self.conn.execute(sql, params):
            try:
                index = self.index(row["patient"])
            except ValueError:
                continue
            self._write(index, row["field"], json.loads(row["new"]))
            rows += 1
        return rows

    def _check_snapshot(self):
        """Read the snapshot file and check it against this population and database without changing anything.
        Returns what `_apply_snapshot` needs; raises (state_file.Unusable with the reason) to replay instead."""
        loaded = self.snapshots.read()
        meta = loaded.meta
        expected = state_file.stamp(self.arrays, seed=self.seed, baseline=self.snapshots.baseline,
                                  replay=state_file.code_digest(Population._write))
        if meta["stamp"] != expected:
            differs = sorted(key for key in expected if meta["stamp"].get(key) != expected[key])
            raise state_file.Unusable(f"stamp differs ({', '.join(differs)})")
        for name, column in loaded.columns.items():
            if column.dtype != self.arrays[name].dtype or column.shape != self.arrays[name].shape:
                raise state_file.Unusable(f"column {name} has another dtype or shape")
        state_file.check_database(self.conn, meta)
        dirty = set(meta["dirty"]) | state_file.purged_between(self.conn, meta["purge_seq"], self._start_purge_seq)
        indexes = sorted(index for index in map(self._index_of, dirty) if index is not None)
        observed = {(int(i), key): value for i, key, value in loaded.observed}
        text = {(int(i), key): value for i, key, value in loaded.text}
        return loaded, indexes, observed, text

    def _apply_snapshot(self, loaded, indexes, observed, text):
        """Restore from the checked file, then rebuild dirty patients and replay the transitions after it.

        Equivalence with a full replay: every value is an absolute replacement, so a memory cell ends at the latest
        row that writes it. The file holds, per cell, the latest row at or below R (or the baseline); the tail applies
        the latest row above R of each key in rowid order, so a cell written above R ends at its latest row there, and
        a cell that is not keeps the file's value. Rowid order keeps this true even if two keys address the same cell
        (the single-word fields the replay comment warns of). A dirty patient is the baseline plus all his rows, which
        is his replay image by definition; replaying his tail rows again changes nothing."""
        meta = loaded.meta
        # Dirty patients keep the baseline (which the start's glucose adjustment has already touched).
        baseline = {name: self.arrays[name][..., indexes].copy() for name in loaded.columns} if indexes else {}
        for name, column in loaded.columns.items():
            np.copyto(self.arrays[name], column, casting="no")
            if indexes:
                self.arrays[name][..., indexes] = baseline[name]
        skip = set(indexes)
        self._observed = {key: value for key, value in observed.items() if key[0] not in skip}
        self._text = {key: value for key, value in text.items() if key[0] not in skip}
        self._touched = set(loaded.columns)
        rows = sum(self._replay(state_file.PATIENT, (ids.patient(index + 1),)) for index in indexes)
        tail = self._replay(state_file.TAIL, (meta["covered"],))
        self._snapshot_key = (meta["covered"], meta["purge_seq"], 0)
        return {"path": "snapshot", "covered_rowid": meta["covered"], "tail_rows": tail, "dirty": len(indexes),
                "dirty_rows": rows, "columns": len(loaded.columns), "snapshot_written_at": meta.get("written_at")}

    def _index_of(self, patient):
        return self.index_or_none(patient) if isinstance(patient, str) and ids.PATIENT_RE.match(patient) else None

    def take_snapshot(self):
        """Copy what the snapshot file stores, under the lock and with the rowid it covers read in the same critical
        section, so no transition can land between the two. None when nothing changed since the last file."""
        stamp = state_file.stamp(self.arrays, seed=self.seed, baseline=self.snapshots.baseline,
                                 replay=state_file.code_digest(Population._write))
        began = time.perf_counter()
        with self.lock:
            if self._journal is not None:
                raise RuntimeError("A snapshot cannot be taken inside a population transaction.")
            covered, anchor, seq = state_file.cover(self.conn)
            key = (covered, seq, len(self._dirty))
            if key == self._snapshot_key:
                return None
            purged = state_file.purged_between(self.conn, self._start_purge_seq, seq)
            dirty = self._dirty | {index for index in map(self._index_of, purged) if index is not None}
            columns = {name: self._journaled.get(name, self.arrays[name]).copy() for name in sorted(self._touched)}
            observed = json.dumps([[i, key, value] for (i, key), value in self._observed.items()], ensure_ascii=False)
            text = json.dumps([[i, key, value] for (i, key), value in self._text.items()], ensure_ascii=False)
            order = self.snapshots.next_seq()
            database = state_file.database_id(self.conn)
        taken_ms = round((time.perf_counter() - began) * 1000, 2)
        meta = {"stamp": stamp, "database": database, "covered": covered, "anchor": anchor, "purge_seq": seq,
                "prune_upto": self._start_purge_seq, "dirty": sorted(ids.patient(index + 1) for index in dirty),
                "columns": sorted(columns), "written_at": clock.real.iso()}
        return state_file.Taken(order, key, meta, columns, observed.encode(), text.encode(), db_file=self._db_file,
                                taken_ms=taken_ms)

    def snapshot_written(self, taken):
        self._snapshot_key = taken.key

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
        # Every journaled change and every replayed row comes through here; anything else that changes the arrays
        # must be derived on start or handled in state_file.py's list, or a snapshot would keep what a replay drops.
        if field == "@external":
            return
        if field.startswith("@observed:"):
            self._observed[i, field[10:]] = value
        elif field.startswith("ever:"):
            key, word = field.rsplit(":", 1)
            self.arrays[key][int(word), i] = value
            self._touched.add(key)
        elif field not in self.arrays:
            self._text[i, field] = value
        elif self.arrays[field].ndim == 2:
            self.arrays[field][:, i] = value
            self._touched.add(field)
        else:
            self.arrays[field][i] = np.nan if value is None else value
            self._touched.add(field)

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
                    # `previous` is the rounded `_read` value, so the row may now differ from its replay image.
                    self._dirty.add(i)
                refresh_traits(self.arrays, slice(None))
                self.counters = Counters(self.arrays)
                self.rebuild_groups()
                raise
            else:
                if self._journaled:
                    # Committed rows only: the journaled copy is what a replay of the table would give.
                    for _, i, _, field, _, new, _ in self._journal:
                        if field in self._journaled:
                            self._journaled[field][i] = np.nan if new is None else new
                for counts, current, fields, flow, group_flow in self._event_changes:
                    if group_flow:
                        self.group_counts[group_flow[0]] -= 1
                        self.group_counts[group_flow[1]] += 1
                        self.stream.group_flows[group_flow] += 1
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
        group_before = self.group_of(i)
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
        group_after = self.group_of(i)
        self._event_changes.append((counts, current, fields, flow,
                                    (group_before, group_after) if group_before != group_after else None))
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
        if not isinstance(patient, str) or not ids.PATIENT_RE.match(patient):
            return
        i = self.index_or_none(patient)
        if i is None:
            # A real patient outside the cohort: his star sits beside it, placed from his ledger.
            self.place(patient)
            return False
        if not self.arrays["live"][i] and (event.get("source") or "app") == "app":
            # An app event means a real person now reports for this cohort member: his ledger drives him.
            if self.place(patient) is None:
                self.mark_live(patient)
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
            if self._spec(i).state_field != "level":
                self._restate(i, patient, result)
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
            self._dirty.add(index)  # The journal's old values are rounded; a start rebuilds him from the baseline.
            refresh_traits(self.arrays, index)
            self.counters = Counters(self.arrays)
            self.rebuild_groups()
            self.stream.invalidate()
            self.external_revision += 1

    def state_of(self, patient):
        i = self.index_or_none(patient)
        if i is None:
            if patient in self.placed:
                return self._overlay_state(patient)
            raise ValueError("Patient outside the population.")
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
            **self._disease_fields(i),
        }

    def _disease_fields(self, i):
        a = self.arrays
        spec = self._spec(i)
        tx = int(a["tx_day"][i])
        dstate = int(a["dstate"][i])
        return {"disease": spec.id if spec else None, "dstate": dstate if dstate >= 0 else None,
                "weeks_on": max(0.0, (clock.today().toordinal() - tx) / 7) if tx else None}

    def _overlay_state(self, patient):
        row = self.placed[patient]
        return {"patient": patient, "points": {}, "level": row.get("level"), "stage": None, "regimen": None,
                "ecog": None, "metastatic": None, "age": row.get("age"), "months_since_surgery": None,
                "live": True, "doctor": ids.doctor(row["doctor_index"] + 1), "disease": row["disease"],
                "dstate": row.get("dstate"), "weeks_on": row.get("weeks_on"), "overlay": True,
                **({"x_cea": row["x_cea"]} if row.get("x_cea") is not None else {})}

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
            "levels": self.level_counts(), "groups": list(self.group_counts), "totals": self.stream.totals(),
            "beacons": self.beacons(),
            "tour_patient": next((patient for patient in self.detail_patient_ids
                                  if (index := self.index_or_none(patient)) is not None and not self.arrays["live"][index]), None),
            "recent_events": bus.recent(100),
        }
