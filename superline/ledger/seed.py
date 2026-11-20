"""Install the cohort snapshot and pre-launch daily check-ins exactly once."""
import json
from datetime import date, datetime, timedelta

from .. import clock, db, ids
from ..config import CONFIG, ROOT

PADS = [3, 3, 2, 3, 3, 2, 3, 2, 3, 2, 2, 3, 2, 3, 2, 2, 3, 2, 2, 2, 3, 2, 2, 3, 2, 2, 2, 3, 2, 2, 2, 2, 3, 2, 2]
NOCTURIA = [2, 2, 3, 2, 2, 2, 1, 2, 2, 3, 2, 2, 2, 2, 1, 2, 2, 2, 3, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2]
SETS = [1, 0, 0, 0, 1, 0, 0]


def _rows(patient, cutoff):
    cohort = json.loads((ROOT / "data/seed/cohort.json").read_text(encoding="utf-8"))
    for record in cohort["patients"]:
        pid = ids.from_cohort(record["id"])
        if patient is None or patient == pid:
            for fact in record["facts"]:
                yield pid, fact["point"], fact["value"], fact["observed_at"], fact["source"]
    if patient is None or patient == ids.ZHOU:
        day = date(2026, 10, 18)
        for index in range((cutoff - day).days):
            iso = (day + timedelta(days=index)).isoformat()
            for point, values in (("x_pads", PADS), ("x_nocturia", NOCTURIA), ("x_pfmt_sets", SETS)):
                yield ids.ZHOU, point, values[index % len(values)], iso, "历史打卡"


def _insert(conn, patient, cutoff):
    conn.executemany(
        "INSERT INTO facts(patient,point,value_json,observed_at,recorded_at,source_kind,source_text) VALUES (?,?,?,?,?,'seed',?)",
        ((pid, point, json.dumps(value, ensure_ascii=False), when, clock.real.iso(), source)
         for pid, point, value, when, source in _rows(patient, cutoff)),
    )


def seed():
    with db.tx() as conn:
        if conn.execute("SELECT 1 FROM meta WHERE key='s1_seed_cutoff'").fetchone():
            return
        configured = datetime.fromisoformat(CONFIG.start)
        cutoff = (configured.astimezone(clock.TZ) if configured.tzinfo else configured).date()
        _insert(conn, None, cutoff)
        conn.execute("INSERT INTO meta VALUES ('s1_seed_cutoff',?)", (cutoff.isoformat(),))


def restore_zhou(conn):
    cutoff = conn.execute("SELECT value FROM meta WHERE key='s1_seed_cutoff'").fetchone()[0]
    _insert(conn, ids.ZHOU, date.fromisoformat(cutoff))
