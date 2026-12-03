"""Per-patient profile records: how superline addresses the person, the quick actions their app shows, a treatment
schedule and the questionnaires their care plan includes.

Every value is data about one patient: it comes from a seed file (`data/seed/patients/*.json`, operator reseed) or
from the model (`condition_record` or `mem_remember` with `address_as`). Code never holds a patient's name, schedule or plan; a patient
with no record gets the generic behaviour.
"""
from __future__ import annotations

import hmac
import json
from datetime import date

from . import clock, db, ids, points

KEYS = {"condition", "forecast_spec", "address_as", "quick_actions", "injection", "scales", "hospital_login", "care_team", "simulated_hospital",
        "kept_for"}
SCALE_IDS = ("ICIQ", "EPIC26", "SSRS", "PFMT")
ACTION_KINDS = {"camera", "fill", "send"}


class ProfileError(ValueError):
    pass


def _check(key, value):
    """Shape checks only (types, lengths, closed ids); what the values say is the patient's own data."""
    if key not in KEYS:
        raise ProfileError(f"unknown profile key {key!r}")
    if key == "condition":
        from .wm import specs
        valid = ("other", *(spec.id for spec in specs.specs()))
        if not isinstance(value, dict) or value.get("spec_id") not in valid:
            raise ProfileError("unknown condition")
        for field in ("condition_name", "regimen"):
            if field in value and (not isinstance(value[field], str) or not 0 < len(value[field].strip()) <= 160):
                raise ProfileError(f"invalid {field}")
        if "started_on" in value:
            start = value["started_on"]
            try:
                parsed = date.fromisoformat(start)
                if not value.get("regimen") or parsed.isoformat() != start or parsed > clock.real.today():
                    raise ValueError
            except (TypeError, ValueError):
                raise ProfileError("invalid treatment start date") from None
        return value
    if key == "forecast_spec":
        from .wm import specs
        if value not in {spec.id for spec in specs.specs()}:
            raise ProfileError("unknown forecast spec")
        return value
    if key == "address_as":
        if not isinstance(value, str) or not 0 < len(value.strip()) <= 20:
            raise ProfileError("address_as must be 1-20 characters")
        return value.strip()
    if key == "kept_for":
        # The family member this record is kept for, as the person speaking calls them ("爸爸"): a carer runs the app.
        relation = value.strip().removeprefix("我") if isinstance(value, str) else ""
        if not 0 < len(relation) <= 12:
            raise ProfileError("kept_for must be 1-12 characters")
        return relation
    if key == "quick_actions":
        if not isinstance(value, list) or len(value) > 12:
            raise ProfileError("quick_actions must be a list of at most 12 actions")
        for item in value:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str) or not isinstance(item.get("label"), str)
                    or item.get("action") not in ACTION_KINDS
                    or (item["action"] != "camera" and not isinstance(item.get("text"), str))):
                raise ProfileError("each quick action needs id, label, action and (except camera) text")
        return value
    if key == "injection":
        days = value.get("every_days") if isinstance(value, dict) else None
        if type(days) is not int or not 1 <= days <= 400:
            raise ProfileError("injection needs every_days 1-400")
        drug = value.get("drug")
        if drug is not None and (not isinstance(drug, str) or len(drug) > 40):
            raise ProfileError("injection drug must be a short string")
        return {"every_days": days, "drug": drug}
    if key == "care_team":
        if value != [] and not points.valid_care_team(value):
            raise ProfileError("care_team needs entries with department and optional doctor")
        return value
    if key == "simulated_hospital":
        if type(value) is not bool:
            raise ProfileError("simulated_hospital must be a boolean")
        return value
    if key == "hospital_login":
        if (not isinstance(value, dict) or not isinstance(value.get("card"), str) or not isinstance(value.get("name"), str)
                or not value["card"].strip() or not value["name"].strip() or len(value["card"]) > 20 or len(value["name"]) > 30):
            raise ProfileError("hospital_login needs card (<=20) and name (<=30)")
        return {"card": "".join(value["card"].split()), "name": value["name"].strip()}
    if not isinstance(value, list) or any(item not in SCALE_IDS for item in value):
        raise ProfileError(f"scales must be a list of {', '.join(SCALE_IDS)}")
    return list(dict.fromkeys(value))


def get(patient: str, conn=None) -> dict:
    rows = (conn or db.connect()).execute("SELECT key, value_json FROM patient_profile WHERE patient=?", (patient,))
    return {row["key"]: json.loads(row["value_json"]) for row in rows}


def value(patient: str, key: str, default=None):
    return get(patient).get(key, default)


def put(patient: str, key: str, value, source: str, conn=None) -> None:
    if not ids.PATIENT_RE.fullmatch(patient or ""):
        raise ProfileError("bad patient id")
    checked = _check(key, value)
    (conn or db.connect()).execute(
        """INSERT INTO patient_profile(patient,key,value_json,source,updated_at) VALUES (?,?,?,?,?)
           ON CONFLICT(patient,key) DO UPDATE SET value_json=excluded.value_json, source=excluded.source,
           updated_at=excluded.updated_at""",
        (patient, key, json.dumps(checked, ensure_ascii=False), source, clock.real.iso()))


def drop(patient: str, key: str, conn=None) -> None:
    (conn or db.connect()).execute("DELETE FROM patient_profile WHERE patient=? AND key=?", (patient, key))


def simulated_hospital(patient: str) -> bool:
    return db.connect().execute(
        "SELECT 1 FROM patient_profile WHERE patient=? AND key='simulated_hospital' AND value_json='true'", (patient,),
    ).fetchone() is not None


def hospital_patient(card: str, name: str) -> str | None:
    """The patient whose simulated-hospital login (profile record) matches this card number and name."""
    card, name = "".join((card or "").split()), (name or "").strip()
    rows = db.connect().execute("SELECT patient, value_json FROM patient_profile WHERE key='hospital_login'").fetchall()
    found = []
    for row in rows:
        login = json.loads(row["value_json"])
        if hmac.compare_digest(login["card"].encode(), card.encode()) & hmac.compare_digest(
                login["name"].encode(), name.encode()):
            found.append(row["patient"])
    return found[0] if len(found) == 1 and simulated_hospital(found[0]) else None


def address_as(patient: str) -> str | None:
    return value(patient, "address_as")


def kept_for(patient: str) -> str | None:
    """The family member whose health this account's record holds, when a carer runs the app; None for one's own."""
    return value(patient, "kept_for")
