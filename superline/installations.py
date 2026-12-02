"""Installation credentials, patient allocation and account recovery."""
import hashlib
import hmac
import os
import re
import secrets
import tempfile
import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import db, ids
from .config import CONFIG

LEGACY = re.compile(r"sl1\.[a-f0-9-]{36}\.[a-f0-9]{64}")
OPEN = re.compile(r"sl2\.[a-f0-9]{64}")
ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
CODE = re.compile(f"[{ALPHABET}]{{16}}")


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def bearer(authorization):
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() == "bearer" and (OPEN.fullmatch(token) or LEGACY.fullmatch(token)):
        return token
    return None


def patients():
    return [row[0] for row in db.connect().execute(
        "SELECT owner FROM installations WHERE digest NOT IN (SELECT digest FROM account_deletions)")]


def page_key(owner):
    row = db.connect().execute(
        "SELECT digest FROM installations WHERE owner=? AND digest NOT IN (SELECT digest FROM account_deletions)",
        (owner,)).fetchone()
    return row[0] if row else None


def resolve(token):
    if not (OPEN.fullmatch(token) or LEGACY.fullmatch(token)):
        return None
    row = db.connect().execute(
        "SELECT owner FROM installations WHERE digest=? AND digest NOT IN (SELECT digest FROM account_deletions)",
        (digest(token),)).fetchone()
    return row[0] if row else None


def _allocate(conn, existing_patients):
    from .purge import plan

    row = conn.execute("SELECT value FROM meta WHERE key='installation_hwm'").fetchone()
    number = max(CONFIG.pop_n, int(row[0]) if row else 0)
    while number < 999999:
        number += 1
        patient = ids.patient(number)
        if patient in existing_patients or conn.execute("SELECT 1 FROM installations WHERE owner=?", (patient,)).fetchone():
            continue
        if any(plan(conn, patient)["tables"].values()):
            continue
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('installation_hwm',?)", (str(number),))
        return patient
    return None


def rate_count(conn, kind, key, now, period, *, take=False):
    window = now // period
    conn.execute("DELETE FROM account_limits WHERE expires<=?", (now,))
    if take:
        conn.execute(
            """INSERT INTO account_limits(kind,key,expires,count) VALUES (?,?,?,1)
               ON CONFLICT(kind,key) DO UPDATE SET count=count+1""",
            (kind, key, (window + 1) * period))
        return
    row = conn.execute("SELECT count FROM account_limits WHERE kind=? AND key=?", (kind, key)).fetchone()
    return row[0] if row else 0


def deny(conn, reason, now, status, retry_after=None):
    """Count a refusal by reason (`account_limits` kind 'denied', a UTC day) and return its reply."""
    rate_count(conn, "denied", reason, now, 86400, take=True)
    return {"reason": reason, "retry_after": retry_after}, status


class RecoveryUnavailable(Exception):
    pass


def key_file(name, *, create=False):
    """A 32-byte key in the secrets directory. When `create` allows it, a missing file is written once (mode 0600)."""
    path = CONFIG.secrets_dir / name
    try:
        key = path.read_bytes()
    except FileNotFoundError:
        if not create:
            raise
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.stem}-") as pending:
            pending.write(secrets.token_bytes(32))
            pending.flush()
            os.fsync(pending.fileno())
            try:
                os.link(pending.name, path)
            except FileExistsError:
                pass
        key = path.read_bytes()
    if len(key) != 32:
        raise ValueError(f"invalid {name}")
    return key


def _cipher(*, create=False):
    try:
        return AESGCM(key_file("account-recovery.key", create=create))
    except (OSError, ValueError) as exc:
        raise RecoveryUnavailable from exc


def _format_code(raw):
    return "-".join(raw[offset:offset + 4] for offset in range(0, len(raw), 4))


def _rotate(conn, patient, *, legacy_hash=None):
    raw = "".join(secrets.choice(ALPHABET) for _ in range(16))
    nonce = secrets.token_bytes(12)
    encrypted_exists = conn.execute("SELECT 1 FROM account_recovery WHERE code_ciphertext IS NOT NULL LIMIT 1").fetchone()
    encrypted = nonce + _cipher(create=encrypted_exists is None).encrypt(nonce, raw.encode(), patient.encode())
    conn.execute("""INSERT INTO account_recovery(patient,code_hash,code_ciphertext,legacy_code_hash) VALUES (?,?,?,?)
                   ON CONFLICT(patient) DO UPDATE SET code_hash=excluded.code_hash,
                     code_ciphertext=excluded.code_ciphertext,legacy_code_hash=excluded.legacy_code_hash""",
                 (patient, digest(raw), encrypted, legacy_hash))
    return _format_code(raw)


def enroll(token, ip, existing_patients):
    now, key = int(time.time()), digest(token)
    with db.tx() as conn:
        known = resolve(token)
        if known:
            return {"patient_id": known}, 200
        if (not OPEN.fullmatch(token) or
                conn.execute("SELECT 1 FROM retired_installations WHERE digest=?", (key,)).fetchone() or
                conn.execute("SELECT 1 FROM account_deletions WHERE digest=?", (key,)).fetchone()):
            return {"reason": "invalid_installation"}, 401
        patient, denied = open_account(conn, key, digest(ip), now, existing_patients)
        if denied:
            return denied
        return {"patient_id": patient, "recovery_code": _rotate(conn, patient)}, 201


def open_account(conn, key, source, now, existing_patients):
    """Give a new installation (digest `key`) a new account under the enrollment limits: (patient, None) or (None, denial)."""
    if not CONFIG.enrollment_enabled:
        return None, deny(conn, "enrollment_disabled", now, 503)
    if rate_count(conn, "enroll_ip", source, now, 3600) >= CONFIG.enrollment_per_ip_hour:
        return None, deny(conn, "enrollment_ip_hour", now, 429, 3600 - now % 3600)
    if rate_count(conn, "enroll_global", "", now, 86400) >= CONFIG.enrollment_per_day:
        return None, deny(conn, "enrollment_day", now, 429, 86400 - now % 86400)
    patient = _allocate(conn, existing_patients)
    if not patient:
        return None, deny(conn, "enrollment_capacity", now, 503)
    conn.execute("INSERT INTO installations(digest,owner) VALUES (?,?)", (key, patient))
    rate_count(conn, "enroll_ip", source, now, 3600, take=True)
    rate_count(conn, "enroll_global", "", now, 86400, take=True)
    return patient, None


def recovery_code(token, *, rotate=False):
    with db.tx() as conn:
        patient = resolve(token)
        if not patient:
            return {"reason": "invalid_installation"}, 401
        if rotate:
            conn.execute("DELETE FROM account_recovery_receipts WHERE patient=?", (patient,))
            return {"recovery_code": _rotate(conn, patient)}, 200
        row = conn.execute("SELECT code_hash,code_ciphertext FROM account_recovery WHERE patient=?", (patient,)).fetchone()
        if row is None or row["code_ciphertext"] is None:
            # Old deployments only stored a hash. Keep that code usable until rotation or transfer.
            return {"recovery_code": _rotate(conn, patient, legacy_hash=row["code_hash"] if row else None)}, 200
        encrypted = row["code_ciphertext"]
        try:
            raw = _cipher().decrypt(encrypted[:12], encrypted[12:], patient.encode()).decode("ascii")
        except (InvalidTag, ValueError) as exc:
            raise RecoveryUnavailable from exc
        return {"recovery_code": _format_code(raw)}, 200


def recover(token, ip, code):
    now, key, source = int(time.time()), digest(token), digest(ip)
    raw = code.strip().replace("-", "").replace(" ", "").upper()
    candidate = digest(raw)
    with db.tx() as conn:
        if (not OPEN.fullmatch(token) or
                conn.execute("SELECT 1 FROM retired_installations WHERE digest=?", (key,)).fetchone()):
            return {"reason": "invalid_installation"}, 401
        if bound := conn.execute("SELECT owner FROM installations WHERE digest=?", (key,)).fetchone():
            # A caller may retry after losing a successful response. The old code never binds another device.
            receipt = conn.execute(
                "SELECT code_hash FROM account_recovery_receipts WHERE patient=? AND expires>?",
                (bound["owner"], now)).fetchone()
            if receipt and resolve(token) and hmac.compare_digest(candidate, receipt["code_hash"]):
                return {"patient_id": bound["owner"]}, 200
            return {"reason": "installation_bound"}, 409
        if rate_count(conn, "recover_ip", source, now, 3600) >= CONFIG.recovery_per_ip_hour:
            return deny(conn, "recovery_ip_hour", now, 429, 3600 - now % 3600)
        rate_count(conn, "recover_ip", source, now, 3600, take=True)
        if not CODE.fullmatch(raw):
            return {"reason": "invalid_recovery_code"}, 401
        if rate_count(conn, "recover_code", candidate, now, 3600) >= CONFIG.recovery_per_code_hour:
            return deny(conn, "recovery_code_hour", now, 429, 3600 - now % 3600)
        rate_count(conn, "recover_code", candidate, now, 3600, take=True)
        row = conn.execute(
            """SELECT r.patient,r.code_hash,r.legacy_code_hash,i.digest FROM account_recovery r
               JOIN installations i ON i.owner=r.patient
               WHERE (r.code_hash=? OR r.legacy_code_hash=?) AND i.digest NOT IN (SELECT digest FROM account_deletions)""",
            (candidate, candidate)).fetchone()
        if row is None or not (hmac.compare_digest(candidate, row["code_hash"])
                               or hmac.compare_digest(candidate, row["legacy_code_hash"] or "0" * 64)):
            return {"reason": "invalid_recovery_code"}, 401
        patient = row["patient"]
        conn.execute("INSERT INTO retired_installations VALUES (?,'recovered')", (row["digest"],))
        conn.execute("UPDATE installations SET digest=? WHERE owner=?", (key, patient))
        conn.execute("DELETE FROM account_limits WHERE kind='recover_code' AND key=?", (candidate,))
        conn.execute("DELETE FROM account_recovery_receipts WHERE expires<=?", (now,))
        conn.execute("INSERT OR REPLACE INTO account_recovery_receipts VALUES (?,?,?)", (patient, candidate, now + 3600))
        return {"patient_id": patient, "recovery_code": _rotate(conn, patient)}, 200
