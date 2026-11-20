"""Install the cohort snapshot and pre-launch daily check-ins exactly once."""
import json
from datetime import date, datetime, timedelta

from .. import clock, db, ids
from ..config import CONFIG, ROOT

PADS = [3, 3, 2, 3, 3, 2, 3, 2, 3, 2, 2, 3, 2, 3, 2, 2, 3, 2, 2, 2, 3, 2, 2, 3, 2, 2, 2, 3, 2, 2, 2, 2, 3, 2, 2]
NOCTURIA = [2, 2, 3, 2, 2, 2, 1, 2, 2, 3, 2, 2, 2, 2, 1, 2, 2, 2, 3, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2]
SETS = [1, 0, 0, 0, 1, 0, 0]
SURGERY_DAY = "2026-08-23"
SURGERY_NAME = "机器人辅助根治性前列腺切除术"
INJECTION_DAY = "2026-08-27"
INJECTION_DRUG = "曲普瑞林"
OLD_SOURCE = "补充（虚构）"
HISTORY_SOURCE = "既往记录"


def _rows(patient, cutoff):
    cohort = json.loads((ROOT / "data/seed/cohort.json").read_text(encoding="utf-8"))
    for record in cohort["patients"]:
        pid = ids.from_cohort(record["id"])
        if patient is None or patient == pid:
            for fact in record["facts"]:
                point, value, when, source = (fact[key] for key in ("point", "value", "observed_at", "source"))
                if (pid, point, when) == (ids.ZHOU, "point_182", SURGERY_DAY):
                    value, source = SURGERY_NAME, HISTORY_SOURCE
                yield pid, point, value, when, HISTORY_SOURCE if source == OLD_SOURCE else source
    if patient is None or patient == ids.ZHOU:
        yield ids.ZHOU, "x_injection", INJECTION_DRUG, INJECTION_DAY, HISTORY_SOURCE
        day = date(2026, 10, 18)
        for index in range((cutoff - day).days):
            iso = (day + timedelta(days=index)).isoformat()
            for point, values in (("x_pads", PADS), ("x_nocturia", NOCTURIA), ("x_pfmt_sets", SETS)):
                yield ids.ZHOU, point, values[index % len(values)], iso, "历史打卡"


def _insert(conn, patient, cutoff):
    stamp = clock.real.iso()
    conn.executemany(
        "INSERT INTO facts(patient,point,value_json,observed_at,recorded_at,source_kind,source_text) VALUES (?,?,?,?,?,'seed',?)",
        ((pid, point, json.dumps(value, ensure_ascii=False), when, stamp, source)
         for pid, point, value, when, source in _rows(patient, cutoff)),
    )


def _update_history(conn):
    if conn.execute("SELECT 1 FROM meta WHERE key='s11_seed_history'").fetchone():
        return
    stamp = clock.real.iso()
    conn.execute("UPDATE facts SET source_text=? WHERE source_kind='seed' AND source_text=?",
                 (HISTORY_SOURCE, OLD_SOURCE))
    conn.execute("UPDATE facts SET recorded_at=? WHERE source_kind='seed' AND recorded_at>?", (stamp, stamp))
    conn.execute("""UPDATE bookings SET created_at=? WHERE created_at>? AND EXISTS (
        SELECT 1 FROM facts WHERE patient=bookings.patient AND source_kind IN ('seed','booking') AND point='x_booking'
        AND (source_ref=bookings.id OR value_json=json_quote(bookings.id)))""", (stamp, stamp))
    conn.execute("""UPDATE facts SET observed_at=min(observed_at, ?), recorded_at=min(recorded_at, ?)
        WHERE point='x_booking' AND source_kind IN ('seed','booking') AND (observed_at>? OR recorded_at>?)""",
                 (stamp[:10], stamp, stamp, stamp))
    conn.execute("""UPDATE facts SET value_json=?,source_text=? WHERE patient=? AND point='point_182'
        AND source_kind='seed' AND observed_at=?""",
                 (json.dumps(SURGERY_NAME, ensure_ascii=False), HISTORY_SOURCE, ids.ZHOU, SURGERY_DAY))
    for point, value, day in (("point_182", SURGERY_NAME, SURGERY_DAY), ("x_injection", INJECTION_DRUG, INJECTION_DAY)):
        conn.execute("""INSERT INTO facts(patient,point,value_json,observed_at,recorded_at,source_kind,source_text)
            SELECT ?, ?, ?, ?, ?, 'seed', ?
            WHERE NOT EXISTS (SELECT 1 FROM facts WHERE patient=? AND point=? AND substr(observed_at,1,10)=?)""",
                     (ids.ZHOU, point, json.dumps(value, ensure_ascii=False), day, stamp,
                      HISTORY_SOURCE, ids.ZHOU, point, day))
    conn.execute("INSERT INTO meta VALUES ('s11_seed_history','1')")


def seed():
    with db.tx() as conn:
        if conn.execute("SELECT 1 FROM meta WHERE key='s1_seed_cutoff'").fetchone():
            _update_history(conn)
            return
        configured = datetime.fromisoformat(CONFIG.start)
        cutoff = (configured.astimezone(clock.TZ) if configured.tzinfo else configured).date()
        _insert(conn, None, cutoff)
        conn.execute("INSERT INTO meta VALUES ('s1_seed_cutoff',?)", (cutoff.isoformat(),))
        conn.execute("INSERT INTO meta VALUES ('s11_seed_history','1')")


def restore_zhou(conn):
    cutoff = conn.execute("SELECT value FROM meta WHERE key='s1_seed_cutoff'").fetchone()[0]
    _insert(conn, ids.ZHOU, date.fromisoformat(cutoff))
