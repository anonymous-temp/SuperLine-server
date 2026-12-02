"""Sign-in and account binding with a mobile number and a texted six-digit code.

The installation's device token stays its identity. A verified number gives that installation the account that owns the
number (moving it off its previous phone, as a recovery code does), binds the number to the installation's own account,
or opens a new account under the enrollment limits. Nothing tells whether a number has an account before its code is
proven: sending answers the same for every number, and a wrong code answers the same for every number.

The number is never stored or logged: lookups use an HMAC of it under `account-phone.key`, and the account keeps a masked
form for display. Codes are stored as an HMAC too, live five minutes and die after five wrong tries.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import time

from . import db, installations, sms
from .config import CONFIG

log = logging.getLogger(__name__)

KEY_FILE = "account-phone.key"
CODE_TTL_S = 300
RESEND_S = 60
MAX_ATTEMPTS = 5
# A verified code may be repeated this long by the installation that used it, so a lost reply can be asked again.
RECEIPT_S = 300
MOBILE = re.compile(r"1[3-9][0-9]{9}")
SEPARATORS = re.compile(r"[\s\-()（）]")
CODE = re.compile(r"[0-9]{6}")
IN_USE = "SELECT 1 FROM account_phones UNION ALL SELECT 1 FROM sms_codes LIMIT 1"

UNAVAILABLE = {"reason": "sms_unavailable", "error": "暂时不能用手机号登录，请换一种方式。"}
INVALID_INSTALLATION = {"reason": "invalid_installation"}
INVALID_PHONE = {"reason": "invalid_phone", "error": "请输入 11 位手机号。"}
INVALID_CODE = {"reason": "invalid_sms_code", "error": "验证码不对或已过期，请重新获取。"}
SEND_FAILED = {"reason": "sms_send_failed", "error": "验证码没有发出去，请稍后再试。"}
BOUND_ELSEWHERE = {"reason": "phone_bound_elsewhere", "error": "这个手机号已绑定其他账号。"}
HAS_PHONE = {"reason": "phone_already_set", "error": "这个账号已经绑定了别的手机号。"}
DELETING = {"reason": "account_deleting", "error": "这个手机号的账号正在注销，请稍后再试。"}
TOO_OFTEN = "获取验证码太频繁，请稍后再试。"
RESEND_WAIT = "验证码刚发过，请稍等再重新获取。"
TOO_MANY_TRIES = "尝试次数过多，请稍后再试。"


class Unavailable(Exception):
    """The phone key cannot be read, or must not be created because numbers depend on the lost one."""


def normalize(raw) -> str | None:
    """The 11-digit mainland mobile number in `raw` (spaces, dashes, brackets and a +86, 0086 or 86 prefix allowed)."""
    if not isinstance(raw, str) or len(raw) > 32:
        return None
    value = SEPARATORS.sub("", raw)
    for prefix in ("+86", "0086", "86"):
        if value.startswith(prefix) and len(value) == len(prefix) + 11:
            value = value[len(prefix):]
            break
    return value if MOBILE.fullmatch(value) else None


def masked(number: str) -> str:
    return f"{number[:3]}****{number[-4:]}"


def _key(conn) -> bytes:
    # Written on first use only while nothing depends on it: a lost key must not silently orphan the bound numbers.
    try:
        return installations.key_file(KEY_FILE, create=conn.execute(IN_USE).fetchone() is None)
    except (OSError, ValueError) as exc:
        raise Unavailable from exc


def _key_usable(conn) -> bool:
    try:
        installations.key_file(KEY_FILE)
        return True
    except FileNotFoundError:
        return conn.execute(IN_USE).fetchone() is None
    except (OSError, ValueError):
        return False


def _phone_hash(key: bytes, number: str) -> str:
    return hmac.new(key, b"phone:" + number.encode(), hashlib.sha256).hexdigest()


def _code_hash(key: bytes, phone_hash: str, code: str) -> str:
    return hmac.new(key, f"code:{phone_hash}:{code}".encode(), hashlib.sha256).hexdigest()


def available() -> bool:
    """Whether sign-in by text message can be offered: a provider is configured and the phone key is usable."""
    return sms.sender() is not None and _key_usable(db.connect())


def methods() -> dict:
    """The sign-in methods the app offers (unauthenticated `GET /app/v1/auth/methods`, and bootstrap)."""
    return {"login": {"sms": available(), "recovery_code": True}}


def _record(kind, **fields):
    from .appapi.audit import record

    record(kind, **fields)


def _installation_allowed(conn, token, device) -> bool:
    """A fresh open-enrollment token, or one bound to a live account; never a retired or deleting one."""
    if conn.execute("SELECT 1 FROM retired_installations WHERE digest=?", (device,)).fetchone():
        return False
    if conn.execute("SELECT 1 FROM account_deletions WHERE digest=?", (device,)).fetchone():
        return False
    return bool(installations.OPEN.fullmatch(token) or installations.resolve(token))


def _expire(conn, now):
    conn.execute("DELETE FROM sms_codes WHERE (verified_at IS NULL AND expires<=?) OR verified_at<=?",
                 (now, now - RECEIPT_S))


def _too_often(conn, reason, now, wait, text=TOO_OFTEN):
    payload, status = installations.deny(conn, reason, now, 429, wait)
    return {**payload, "error": text}, status


def _send_limits(conn, device, source, phone_hash, now):
    """None when a code may be sent now (and the counters are taken), else the refusal."""
    row = conn.execute("SELECT sent_at FROM sms_codes WHERE phone_hash=?", (phone_hash,)).fetchone()
    if row and row["sent_at"] + RESEND_S > now:
        return _too_often(conn, "sms_resend_wait", now, row["sent_at"] + RESEND_S - now, RESEND_WAIT)
    checks = (
        ("sms_global", "", 86400, CONFIG.sms_per_day, "sms_day"),
        ("sms_ip", source, 3600, CONFIG.sms_per_ip_hour, "sms_ip_hour"),
        ("sms_device", device, 3600, CONFIG.sms_per_device_hour, "sms_device_hour"),
        ("sms_number", phone_hash, 3600, CONFIG.sms_per_number_hour, "sms_number_hour"),
        ("sms_number_day", phone_hash, 86400, CONFIG.sms_per_number_day, "sms_number_day"),
    )
    for kind, key, period, limit, reason in checks:
        if installations.rate_count(conn, kind, key, now, period) >= limit:
            return _too_often(conn, reason, now, period - now % period)
    for kind, key, period, _, _ in checks:
        installations.rate_count(conn, kind, key, now, period, take=True)
    return None


async def send(token: str, ip: str, raw_phone) -> tuple[dict, int]:
    """Text a new code to the number. The reply is the same whether or not the number has an account."""
    provider = sms.sender()
    if provider is None:
        return UNAVAILABLE, 503
    now = int(time.time())
    device, source = installations.digest(token), installations.digest(ip)
    number = normalize(raw_phone)
    with db.tx() as conn:
        if not _installation_allowed(conn, token, device):
            return INVALID_INSTALLATION, 401
        if number is None:
            return INVALID_PHONE, 400
        key = _key(conn)
        phone_hash = _phone_hash(key, number)
        _expire(conn, now)
        if denied := _send_limits(conn, device, source, phone_hash, now):
            _record("sms_send", outcome=denied[0]["reason"], provider=provider.name)
            return denied
        code = f"{secrets.randbelow(10 ** 6):06d}"
        code_hash = _code_hash(key, phone_hash, code)
        conn.execute("""INSERT OR REPLACE INTO sms_codes(phone_hash,code_hash,device,sent_at,expires,attempts,verified_at)
                        VALUES (?,?,?,?,?,0,NULL)""", (phone_hash, code_hash, device, now, now + CODE_TTL_S))
    try:
        await provider.send(number, code, CODE_TTL_S // 60)
    except Exception as exc:  # noqa: BLE001 - every failure frees the number for an immediate retry
        failure = exc.code if isinstance(exc, sms.SendFailed) else "internal"
        if not isinstance(exc, sms.SendFailed):
            # Only the type: a provider exception may carry the request URL, and the URL may carry the number.
            log.error("text message sender raised %s", type(exc).__name__)
        with db.tx() as conn:
            conn.execute("DELETE FROM sms_codes WHERE phone_hash=? AND code_hash=?", (phone_hash, code_hash))
        _record("sms_send", outcome="failed", provider=provider.name, code=failure)
        return SEND_FAILED, 503
    _record("sms_send", outcome="sent", provider=provider.name)
    return {"sent": True, "resend_after": RESEND_S, "expires_in": CODE_TTL_S}, 200


def verify(token: str, ip: str, raw_phone, raw_code, existing_patients) -> tuple[dict, int]:
    """Prove the number with its code and give this installation the account that owns it (see the module text)."""
    if sms.sender() is None:
        return UNAVAILABLE, 503
    payload, status, outcome = _verify(token, ip, raw_phone, raw_code, existing_patients)
    _record("sms_verify", outcome=outcome)
    return payload, status


def _verify(token, ip, raw_phone, raw_code, existing_patients):
    now = int(time.time())
    device, source = installations.digest(token), installations.digest(ip)
    number = normalize(raw_phone)
    code = raw_code.strip() if isinstance(raw_code, str) else ""
    with db.tx() as conn:
        if not _installation_allowed(conn, token, device):
            return INVALID_INSTALLATION, 401, "invalid_installation"
        if number is None:
            return INVALID_PHONE, 400, "invalid_phone"
        if installations.rate_count(conn, "sms_verify_ip", source, now, 3600) >= CONFIG.sms_verify_per_ip_hour:
            return (*_too_often(conn, "sms_verify_ip_hour", now, 3600 - now % 3600, TOO_MANY_TRIES), "sms_verify_ip_hour")
        installations.rate_count(conn, "sms_verify_ip", source, now, 3600, take=True)
        if not CODE.fullmatch(code):
            return INVALID_CODE, 401, "invalid_sms_code"
        key = _key(conn)
        phone_hash = _phone_hash(key, number)
        _expire(conn, now)
        row = conn.execute("SELECT code_hash,attempts,verified_at FROM sms_codes WHERE phone_hash=? AND device=?",
                           (phone_hash, device)).fetchone()
        if row is None:
            return INVALID_CODE, 401, "invalid_sms_code"
        if not hmac.compare_digest(_code_hash(key, phone_hash, code), row["code_hash"]):
            if row["verified_at"] is None:
                if row["attempts"] + 1 >= MAX_ATTEMPTS:
                    conn.execute("DELETE FROM sms_codes WHERE phone_hash=?", (phone_hash,))
                else:
                    conn.execute("UPDATE sms_codes SET attempts=attempts+1 WHERE phone_hash=?", (phone_hash,))
            return INVALID_CODE, 401, "invalid_sms_code"
        if row["verified_at"] is None:
            conn.execute("UPDATE sms_codes SET verified_at=? WHERE phone_hash=?", (now, phone_hash))
        return _bind(conn, token, device, source, phone_hash, masked(number), now, existing_patients)


def _bind(conn, token, device, source, phone_hash, shown, now, existing_patients):
    """Decide from the current rows only, so repeating a verified request gives the same answer."""
    row = conn.execute("SELECT patient FROM account_phones WHERE phone_hash=?", (phone_hash,)).fetchone()
    owner = row["patient"] if row else None
    owner_install = None
    if owner:
        found = conn.execute("SELECT digest FROM installations WHERE owner=?", (owner,)).fetchone()
        owner_install = found["digest"] if found else None
        if owner_install and conn.execute("SELECT 1 FROM account_deletions WHERE digest=?", (owner_install,)).fetchone():
            return DELETING, 409, "account_deleting"
    bound = conn.execute("SELECT owner FROM installations WHERE digest=?", (device,)).fetchone()
    if bound:
        patient = bound["owner"]
        if owner == patient:
            return {"patient_id": patient, "phone": shown}, 200, "already_bound"
        if owner:
            return BOUND_ELSEWHERE, 409, "phone_bound_elsewhere"
        if conn.execute("SELECT 1 FROM account_phones WHERE patient=?", (patient,)).fetchone():
            return HAS_PHONE, 409, "phone_already_set"
        conn.execute("INSERT INTO account_phones(patient,phone_hash,masked,bound_at) VALUES (?,?,?,?)",
                     (patient, phone_hash, shown, now))
        return {"patient_id": patient, "phone": shown}, 200, "bound"
    if owner:
        # One phone at a time, as with a recovery code: the previous installation is retired, which also ends its
        # signed page links.
        if owner_install:
            conn.execute("INSERT OR REPLACE INTO retired_installations VALUES (?,'phone')", (owner_install,))
            conn.execute("UPDATE installations SET digest=? WHERE owner=?", (device, owner))
        else:
            conn.execute("INSERT INTO installations(digest,owner) VALUES (?,?)", (device, owner))
        return {"patient_id": owner, "phone": shown}, 200, "signed_in"
    if not installations.OPEN.fullmatch(token):
        return INVALID_INSTALLATION, 401, "invalid_installation"
    patient, denied = installations.open_account(conn, device, source, now, existing_patients)
    if denied:
        return (*denied, denied[0]["reason"])
    conn.execute("INSERT INTO account_phones(patient,phone_hash,masked,bound_at) VALUES (?,?,?,?)",
                 (patient, phone_hash, shown, now))
    return {"patient_id": patient, "phone": shown}, 201, "created"


def account_phone(token: str) -> tuple[dict, int]:
    """The masked number bound to this installation's account, or null."""
    patient = installations.resolve(token)
    if not patient:
        return INVALID_INSTALLATION, 401
    row = db.connect().execute("SELECT masked FROM account_phones WHERE patient=?", (patient,)).fetchone()
    return {"phone": row["masked"] if row else None}, 200
