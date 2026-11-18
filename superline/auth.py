"""Auth helpers shared by every package (P0). See docs/contracts/01-architecture.md "Auth".

- Device token  → patient id: `secrets/devices.json` = {"<token>": "P000043"}
- Operator      → `?k=<token>` once (sets cookie `sl_op`) or the cookie; token in `secrets/operator.token`
- Page token    → `?t=<token>` once (sets cookie `sl_page`); HMAC-SHA256 over "patient|expiry" with
                  `secrets/page.key` (created on first use if missing), valid 12 h of wall time.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time

from .config import CONFIG

PAGE_TTL_S = 12 * 3600


def _devices() -> dict[str, str]:
    raw = CONFIG.secret("devices.json")
    return json.loads(raw) if raw else {}


def device_patient(authorization: str | None) -> str | None:
    """Patient id for an `Authorization: Bearer <token>` header value, else None."""
    if not authorization or not authorization.startswith("Bearer "):
        return None
    tok = authorization[7:].strip()
    for known, patient in _devices().items():
        if hmac.compare_digest(known, tok):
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
    return hmac.compare_digest(got, want)


def _page_key() -> bytes:
    k = CONFIG.secret("page.key")
    if not k:
        CONFIG.secrets_dir.mkdir(parents=True, exist_ok=True)
        k = secrets.token_hex(32)
        p = CONFIG.secrets_dir / "page.key"
        p.write_text(k, encoding="utf-8")
        p.chmod(0o600)
    return k.encode()


def mint_page_token(patient: str, ttl_s: int = PAGE_TTL_S) -> str:
    exp = int(time.time()) + ttl_s
    msg = f"{patient}|{exp}".encode()
    sig = hmac.new(_page_key(), msg, hashlib.sha256).digest()[:18]
    return base64.urlsafe_b64encode(msg + b"|" + sig).decode().rstrip("=")


def check_page_token(token: str | None) -> str | None:
    """Patient id when the page token is valid and unexpired, else None."""
    if not token:
        return None
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        patient, exp, sig = raw.split(b"|", 2)
        if int(exp) < time.time():
            return None
        want = hmac.new(_page_key(), patient + b"|" + exp, hashlib.sha256).digest()[:18]
        return patient.decode() if hmac.compare_digest(sig, want) else None
    except Exception:
        return None


def page_patient(request) -> str | None:
    return check_page_token(request.query_params.get("t") or request.cookies.get("sl_page"))
