"""Atomic daily admission and settlement for device-authenticated model requests."""
from dataclasses import dataclass
from datetime import UTC

from .. import clock, db
from ..config import CONFIG

# DeepSeek chat API limits. Reserve total context for image and hosted-tool calls whose inputs
# expand upstream. Text-only requests can use the serialized size as a conservative estimate.
CONTEXT = 1_000_000
MAX_OUTPUT = 393_216


def day():
    return clock.real.now().astimezone(UTC).date().isoformat()


def init():
    # The service runs one worker. After a crash, an unfinished reservation may have been billed.
    with db.tx() as conn:
        for table in ("model_budget_global", "model_budget_accounts"):
            conn.execute(f"UPDATE {table} SET used=used+reserved,reserved=0 WHERE reserved>0")


def estimate(data, size):
    messages = data.get("messages")
    messages = messages if isinstance(messages, list) else []
    tools = data.get("tools")
    tools = tools if isinstance(tools, list) else []
    expands = any(isinstance(message, dict) and isinstance(message.get("content"), list) and any(
        isinstance(part, dict) and part.get("type") != "text" for part in message["content"]
    ) for message in messages) or any(isinstance(tool, dict) and tool.get("type") != "function" for tool in tools)
    if expands:
        return CONTEXT
    return min(CONTEXT, size + 32 + 8 * (len(messages) + len(tools)))


def completion_cap(data):
    explicit = data.get("max_tokens")
    if type(explicit) is int and 1 <= explicit <= MAX_OUTPUT:
        return explicit
    thinking = data.get("thinking")
    effort = data.get("reasoning_effort")
    mode = thinking.get("type") if isinstance(thinking, dict) else None
    if mode == "disabled" or (mode != "enabled" and effort == "none"):
        return 8192
    return 131072 if effort == "max" else 65536


@dataclass(frozen=True)
class Reservation:
    day: str
    patient: str
    tokens: int
    output_cap: int

    def settle(self, prompt, completion, *, may_have_billed):
        if prompt is not None and completion is not None:
            charge = prompt + completion
        elif may_have_billed:
            charge = self.tokens
        else:
            charge = 0
        with db.tx() as conn:
            conn.execute("UPDATE model_budget_global SET used=used+?,reserved=reserved-? WHERE day=?",
                         (charge, self.tokens, self.day))
            conn.execute("UPDATE model_budget_accounts SET used=used+?,reserved=reserved-? WHERE day=? AND patient=?",
                         (charge, self.tokens, self.day, self.patient))


def reserve(patient, estimated_prompt, requested_output):
    today = day()
    with db.tx() as conn:
        total = conn.execute("SELECT used+reserved FROM model_budget_global WHERE day=?", (today,)).fetchone()
        account = conn.execute("SELECT used+reserved FROM model_budget_accounts WHERE day=? AND patient=?",
                               (today, patient)).fetchone()
        available = min(CONFIG.model_global_daily_tokens - (total[0] if total else 0),
                        CONFIG.model_account_daily_tokens - (account[0] if account else 0))
        # For large or expanded requests, upstream's total context already bounds the charge.
        if available >= CONTEXT:
            cap = requested_output
        else:
            cap = min(requested_output, available - estimated_prompt)
        if cap < 1:
            return None
        tokens = min(CONTEXT, estimated_prompt + cap)
        conn.execute("""INSERT INTO model_budget_global(day,reserved) VALUES (?,?)
                        ON CONFLICT(day) DO UPDATE SET reserved=reserved+excluded.reserved""", (today, tokens))
        conn.execute("""INSERT INTO model_budget_accounts(day,patient,reserved) VALUES (?,?,?)
                        ON CONFLICT(day,patient) DO UPDATE SET reserved=reserved+excluded.reserved""",
                     (today, patient, tokens))
    return Reservation(today, patient, tokens, cap)


def today():
    current = day()
    conn = db.connect()
    total = conn.execute("SELECT used,reserved FROM model_budget_global WHERE day=?", (current,)).fetchone()
    accounts = conn.execute(
        "SELECT patient,used,reserved FROM model_budget_accounts WHERE day=? ORDER BY used DESC,patient", (current,)
    )
    return {"day_utc": current, "global_limit": CONFIG.model_global_daily_tokens,
            "account_limit": CONFIG.model_account_daily_tokens,
            "global": dict(total) if total else {"used": 0, "reserved": 0},
            "accounts": [dict(row) for row in accounts]}
