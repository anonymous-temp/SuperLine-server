"""Patient seed files (`data/seed/patients/<name>.json`) and the generic reset-and-seed used by the operator route.

A seed file is data about one demo patient:

    {"note": "...",
     "profile": {"address_as": "...", "quick_actions": [...], "injection": {...}, "scales": [...]},
     "facts": [{"point": "x_cea", "value": 48.6, "days_ago": 238, "source_text": "..."}, ...]}

Dates are relative to the day of seeding (`days_ago`), so a demo stays current; a text value may name a date the
same way with `{days_ago:N}`, which is replaced by that ISO date. Any patient id can be seeded from any file.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import date, timedelta

from . import clock, db, ids, ledger, profile, purge
from .config import CONFIG, ROOT

SEED_DIR = ROOT / "data" / "seed" / "patients"
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
DAYS = re.compile(r"\{days_ago:(\d{1,4})\}")


class SeedError(ValueError):
    pass


def load(name: str) -> dict:
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise SeedError("seed name must be lowercase letters, digits, '-' or '_'")
    path = SEED_DIR / f"{name}.json"
    if not path.is_file():
        raise SeedError(f"no seed file {name}")
    return json.loads(path.read_text(encoding="utf-8"))


def names() -> list[str]:
    return sorted(path.stem for path in SEED_DIR.glob("*.json"))


def _day(today: date, days_ago) -> str:
    if type(days_ago) is not int or not 0 <= days_ago <= 3650:
        raise SeedError("days_ago must be an integer 0-3650")
    return (today - timedelta(days=days_ago)).isoformat()


def _value(value, today):
    return DAYS.sub(lambda match: _day(today, int(match[1])), value) if isinstance(value, str) else value


def apply(conn, patient: str, seed: dict, *, today: date | None = None) -> dict:
    """Write a seed's profile records and facts for `patient` inside the caller's transaction."""
    if not ids.PATIENT_RE.fullmatch(patient or ""):
        raise SeedError("bad patient id")
    today = today or clock.real.today()
    for key, value in (seed.get("profile") or {}).items():
        profile.put(patient, key, value, "seed", conn=conn)
    batches: dict[tuple[str, str], dict] = defaultdict(dict)
    for fact in seed.get("facts") or []:
        when = _day(today, fact.get("days_ago"))
        batches[(when, fact.get("source_text") or "既往记录")][fact["point"]] = _value(fact["value"], today)
    for (when, source_text), values in sorted(batches.items()):
        ledger.store_batch(conn, [], patient, values, when, "seed", source_text=source_text)
    return {"profile": sorted((seed.get("profile") or {}).keys()), "facts": sum(len(v) for v in batches.values())}


def reset(conn, patient: str) -> dict:
    """Delete every local row of the patient (the platform memory subject is cleared afterwards by the caller)."""
    from .integrations.matching import JobStore
    from .tools import memory

    removed_jobs = JobStore(conn).delete_patient(patient)
    found = purge.purge(conn, patient, uploads_dir=CONFIG.home / "uploads")
    memory.begin_reset(conn, patient)
    return {"removed": found["tables"], "jobs": removed_jobs}


def reset_and_seed(patient: str, name: str | None) -> dict:
    """Reset the patient and, when a seed name is given, seed him from that file. Returns counts and the removed
    trial jobs (the caller tells the match service)."""
    from . import population

    seed = load(name) if name else None
    state = population.get_state()
    with state.lock:
        with db.tx() as conn:
            changes = conn.execute("SELECT field,old FROM transitions WHERE patient=? ORDER BY rowid DESC",
                                   (patient,)).fetchall()
            result = reset(conn, patient)
            seeded = apply(conn, patient, seed) if seed else {"profile": [], "facts": 0}
        try:
            state.index(patient)
        except ValueError:
            pass  # A patient outside the simulated population has no population row to restore.
        else:
            state.restore_patient(patient, changes)
    return {"patient": patient, "seed": name, "removed": result["removed"], "seeded": seeded, "jobs": result["jobs"]}
