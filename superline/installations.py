"""Bind private-distribution installations to fresh, operator-reserved patient slots."""
import hashlib
import hmac
import json
import re

from . import db, ids
from .config import CONFIG

TOKEN = re.compile(r"sl1\.([a-f0-9-]{36})\.([a-f0-9]{64})")


def patients():
    return [row[0] for row in db.connect().execute("SELECT owner FROM installations")]


def page_key(owner):
    row = db.connect().execute("SELECT digest FROM installations WHERE owner=?", (owner,)).fetchone()
    return row[0] if row else None


def resolve(token, legacy):
    match = TOKEN.fullmatch(token)
    if not match:
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    conn = db.connect()
    row = conn.execute("SELECT owner FROM installations WHERE digest=?", (digest,)).fetchone()
    if row:
        return row[0]
    policy = json.loads(CONFIG.secret("enrollment.json") or "{}")
    grant = policy.get("grant", "")
    if not grant or not hmac.compare_digest(hmac.digest(grant.encode(), match[1].encode(), "sha256").hex(), match[2]):
        return None
    with db.tx(conn):
        row = conn.execute("SELECT owner FROM installations WHERE digest=?", (digest,)).fetchone()
        if row:
            return row[0]
        taken = set(patients()) | set(legacy)
        for owner in policy.get("reserved", []):
            if owner not in taken and ids.PATIENT_RE.fullmatch(owner) and ids.patient_num(owner) > CONFIG.pop_n:
                from .purge import plan
                if any(plan(conn, owner)["tables"].values()):
                    continue
                conn.execute("INSERT INTO installations(digest,owner) VALUES (?,?)", (digest, owner))
                return owner
    return None
