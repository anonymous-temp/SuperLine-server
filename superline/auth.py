"""Auth helpers shared by every package (P0). See docs/contracts/01-architecture.md "Auth".

- Device token  → patient id: `secrets/devices.json` = {"<token>": "P400001"}
- Operator      → `?k=<token>` once (sets cookie `sl_op`) or the cookie; token in `secrets/operator.token`
- Page token    → device-signed patient/expiry for App links, valid for 12 h of wall time.
                  Verification also accepts the original page.key format.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time

from . import db, ids, installations
from .config import CONFIG

PAGE_TTL_S = 12 * 3600


def _devices() -> dict[str, str]:
    try:
        values = json.loads(CONFIG.secret("devices.json") or "{}")
    except (OSError, ValueError):
        return {}
    if not isinstance(values, dict):
        return {}
    return {key: patient for key, patient in values.items()
            if key and isinstance(patient, str) and ids.PATIENT_RE.fullmatch(patient)}


def static_device_patients() -> set[str]:
    return set(_devices().values())


def device_patients() -> list[str]:
    """Every patient id that has at least one registered device, sorted. Cloud phone executors (service accounts with no
    patient data) are not patients: no pushes, screening or memory warm-up is done for them."""
    from .errands import executor_ids

    return sorted((static_device_patients() | set(installations.patients())) - executor_ids())


def device_patient(authorization: str | None) -> str | None:
    """Patient id for an `Authorization: Bearer <token>` header value, else None."""
    scheme, _, tok = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not tok:
        return None
    if tok.startswith(("sl1.", "sl2.")):
        return installations.resolve(tok)
    for known, patient in _devices().items():
        if hmac.compare_digest(known.encode(), tok.encode()):
            return patient
    return None


def operator_token() -> str | None:
    return CONFIG.secret("operator.token")


def operator_ok(request) -> bool:
    """True when the request carries the operator token as `?k=` or cookie `sl_op`."""
    want = operator_token()
    if not want:
        return False
    got = request.query_params.get("k") or request.cookies.get("sl_op") or ""
    return hmac.compare_digest(got.encode(), want.encode())


def _page_key(patient: str) -> bytes:
    k = CONFIG.secret("page.key")
    if not k:
        CONFIG.secrets_dir.mkdir(parents=True, exist_ok=True)
        k = secrets.token_hex(32)
        p = CONFIG.secrets_dir / "page.key"
        p.write_text(k, encoding="utf-8")
        p.chmod(0o600)
    rotated = db.connect().execute("SELECT salt FROM page_key_rotations WHERE owner=?", (patient,)).fetchone()
    return hmac.digest(k.encode(), rotated[0].encode(), "sha256") if rotated else k.encode()


def _device_signature(key, payload):
    digest = hmac.digest(key.encode(), payload.encode(), "sha256")
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def mint_page_token(patient: str, ttl_s: int = PAGE_TTL_S, *, device_token: str | None = None) -> str:
    exp = int(time.time()) + ttl_s
    if device_token is not None:
        if device_token.startswith(("sl1.", "sl2.")):
            device_token = hashlib.sha256(device_token.encode()).hexdigest()
        payload = f"{patient}.{exp}"
        return f"{payload}.{_device_signature(device_token, payload)}"
    msg = f"{patient}|{exp}".encode()
    sig = hmac.new(_page_key(patient), msg, hashlib.sha256).digest()[:18]
    return base64.urlsafe_b64encode(msg + b"|" + sig).decode().rstrip("=")


def check_page_token(token: str | None) -> str | None:
    """Patient id when the page token is valid and unexpired, else None."""
    if not token or len(token) > 150:
        return None
    if "." in token:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        patient, exp, sig = parts
        if not ids.PATIENT_RE.fullmatch(patient) or not exp.isascii() or not exp.isdecimal() or int(exp) <= time.time():
            return None
        install = installations.page_key(patient)
        if install and hmac.compare_digest(sig.encode(), _device_signature(install, f"{patient}.{exp}").encode()):
            return patient
        for key, owner in _devices().items():
            if owner == patient and hmac.compare_digest(sig.encode(), _device_signature(key, f"{patient}.{exp}").encode()):
                return patient
        return None
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        if base64.urlsafe_b64encode(raw).decode().rstrip("=") != token:
            return None
        patient, exp, sig = raw.split(b"|", 2)
        if int(exp) < time.time():
            return None
        owner = patient.decode()
        want = hmac.new(_page_key(owner), patient + b"|" + exp, hashlib.sha256).digest()[:18]
        return owner if hmac.compare_digest(sig, want) else None
    except Exception:
        return None


def page_patient(request) -> str | None:
    return check_page_token(request.query_params.get("t") or request.cookies.get("sl_page"))
