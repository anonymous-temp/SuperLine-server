"""Publish current patient activity to the frontier scheduler."""
from collections import Counter
from contextlib import contextmanager

from .. import clock, db
from ..integrations import frontier

_active = Counter()


def busy_patients():
    return frontier.busy_patients()


def refresh(patient):
    held = db.connect().execute(
        """SELECT 1 FROM proposals JOIN patient_profile USING(patient)
           WHERE patient=? AND status='held' AND expires_at>?
             AND key='simulated_hospital' AND value_json='true' LIMIT 1""",
        (patient, clock.real.iso())).fetchone()
    trial = db.connect().execute(
        "SELECT 1 FROM trial_runs WHERE patient=? AND status IN ('queued','running') LIMIT 1", (patient,)).fetchone()
    frontier.set_busy(patient, bool(_active[patient] or held or trial))


@contextmanager
def tool_call(patient):
    _active[patient] += 1
    frontier.set_busy(patient, True)
    try:
        yield
    finally:
        _active[patient] -= 1
        if not _active[patient]:
            del _active[patient]
        refresh(patient)
