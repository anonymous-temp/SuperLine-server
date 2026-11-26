"""Install the fabricated cohort snapshot (data/seed/cohort.json) into the ledger exactly once.

The cohort is the simulated population's calibration sample (ids P000001-P000100); it is not anyone's demo data.
Demo patients are seeded on demand from `data/seed/patients/*.json` (superline.seeds, operator reseed route).
"""
import json

from .. import clock, db, ids
from ..config import CONFIG, ROOT
from datetime import datetime

OLD_SOURCE = "补充（虚构）"
HISTORY_SOURCE = "既往记录"


def _rows():
    cohort = json.loads((ROOT / "data/seed/cohort.json").read_text(encoding="utf-8"))
    for record in cohort["patients"]:
        pid = ids.from_cohort(record["id"])
        for fact in record["facts"]:
            point, value, when, source = (fact[key] for key in ("point", "value", "observed_at", "source"))
            yield pid, point, value, when, HISTORY_SOURCE if source == OLD_SOURCE else source


def seed():
    with db.tx() as conn:
        if conn.execute("SELECT 1 FROM meta WHERE key='s1_seed_cutoff'").fetchone():
            return
        stamp = clock.real.iso()
        conn.executemany(
            "INSERT INTO facts(patient,point,value_json,observed_at,recorded_at,source_kind,source_text) "
            "VALUES (?,?,?,?,?,'seed',?)",
            ((pid, point, json.dumps(value, ensure_ascii=False), when, stamp, source)
             for pid, point, value, when, source in _rows()))
        configured = datetime.fromisoformat(CONFIG.start)
        cutoff = (configured.astimezone(clock.TZ) if configured.tzinfo else configured).date()
        conn.execute("INSERT INTO meta VALUES ('s1_seed_cutoff',?)", (cutoff.isoformat(),))
