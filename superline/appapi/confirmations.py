"""One-time, patient-and-reference scoped confirmation credentials."""
import hashlib
import re
from time import time as wall_now

from .. import clock, db, ids
from ..ledger import RuleError

REFS = {"proposal": re.compile(r"prop_[0-9a-f]{12}"), "trial": re.compile(r"[A-Za-z0-9_.:-]{1,80}")}
TOKEN = re.compile(r"cfm_[A-Za-z0-9_-]{32}")
PROMPT = "请先在 Super-Line 里点确认"


def reference(kind, ref):
    if not isinstance(kind, str) or kind not in REFS or not isinstance(ref, str) or not REFS[kind].fullmatch(ref):
        raise RuleError("invalid_argument", "确认项目编号有误")


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def mint(conn, patient, kind, ref):
    reference(kind, ref)
    token = ids.new_confirm_token()
    conn.execute(
        "INSERT INTO confirm_tokens(token_hash,patient,kind,ref,created_at,expires_wall) VALUES (?,?,?,?,?,?)",
        (_hash(token), patient, kind, ref, clock.real.iso(), wall_now() + 600),
    )
    return token


def consume(patient, kind, ref, token, *, conn=None):
    """Consume once inside the caller's transaction, or open a short transaction."""
    if conn is None:
        with db.tx() as tx:
            return consume(patient, kind, ref, token, conn=tx)
    if not token:
        raise RuleError("confirm_required", PROMPT)
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise RuleError("confirm_invalid", "确认凭证无效")
    token_hash = _hash(token)
    row = conn.execute("SELECT * FROM confirm_tokens WHERE token_hash=?", (token_hash,)).fetchone()
    if row is None or (row["patient"], row["kind"], row["ref"]) != (patient, kind, ref) or row["used_at"] is not None:
        raise RuleError("confirm_invalid", "确认凭证无效或已使用")
    if row["expires_wall"] <= wall_now():
        raise RuleError("confirm_expired", "确认凭证已过期")
    conn.execute("UPDATE confirm_tokens SET used_at=? WHERE token_hash=?", (clock.real.iso(), token_hash))
