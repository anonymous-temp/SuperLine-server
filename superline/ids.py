"""Identifier formats (docs/contracts/00-names.md)."""
from __future__ import annotations

import re
import secrets

PATIENT_RE = re.compile(r"^P\d{6}$")
DOCTOR_RE = re.compile(r"^D\d{6}$")
REQUEST_RE = re.compile(r"^[A-Za-z0-9_.:-]{8,80}$")


def patient(n: int) -> str:
    return f"P{n:06d}"


def patient_num(pid: str) -> int:
    if not PATIENT_RE.match(pid):
        raise ValueError(f"bad patient id {pid!r}")
    return int(pid[1:])


def from_cohort(cid: str) -> str:
    """Expand a short cohort identifier to the population identifier format."""
    return patient(int(cid.lstrip("P")))


def doctor(n: int) -> str:
    return f"D{n:06d}"


def new_proposal() -> str:
    return "prop_" + secrets.token_hex(6)


def new_card() -> str:
    return "card_" + secrets.token_hex(6)


def new_confirm_token() -> str:
    return "cfm_" + secrets.token_urlsafe(24)[:32]
