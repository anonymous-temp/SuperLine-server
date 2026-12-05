"""What a realtime call said and did, kept for the app to write into the personal conversation when the call ends.

The relay keeps the record current while the call runs (one row in `realtime_calls`). The app fetches
`GET /app/v1/realtime/calls/{id}` after the call. An unfinished call from an earlier process is `ended` with outcome
`interrupted`.
A row older than seven days is deleted: by then the app has written the call into its conversation. Account deletion removes the rows
with every other patient-owned row (the table has a `patient` column).

Turns, in the order they happened:
- `{"role": "user", "text": ..., "at": ...}` the person's words as the realtime model's recogniser heard them;
- `{"role": "assistant", "text": ..., "at": ..., "interrupted": bool}` what the assistant said (its transcript; when the
  person cut in, the text is the whole reply the model wrote, `interrupted` true);
- `{"role": "tool", "name": ..., "side": "server" | "phone", "ok": bool, "summary": ..., "at": ...}` a tool the call
  ran: a server tool's own `say` line or error message; a phone tool's name and whether the phone reported success.
"""
from __future__ import annotations

import json
from datetime import timedelta

from .. import clock, db, ids
from ..appapi.audit import AuditRoute as Route
from ..appapi.auth import device_required, respond

RETENTION_DAYS = 7
MAX_TURNS = 400
CALL_ID_CHARS = 40


def new_id():
    import secrets

    return "rtc_" + secrets.token_hex(12)


PROCESS_ID = new_id()


class CallRecord:
    def __init__(self, call_id, patient, model):
        self.id, self.patient, self.model = call_id, patient, model
        self.turns = []
        self._index = {}  # key -> index of the latest turn opened under it
        self._open = set()  # keys whose text is still arriving

    def open_turn(self, key, role, **fields):
        if key in self._open or len(self.turns) >= MAX_TURNS:
            return
        self._index[key] = len(self.turns)
        self._open.add(key)
        self.turns.append({"role": role, "text": "", "at": clock.real.iso(), **fields})

    def is_open(self, key):
        return key in self._open

    def fill(self, key, text):
        """Set the text of a turn that has none yet (a done event that carries the whole transcript)."""
        index = self._index.get(key)
        if index is not None and isinstance(text, str) and not self.turns[index]["text"]:
            self.turns[index]["text"] = text

    def append_text(self, key, text):
        if key in self._open and isinstance(text, str):
            self.turns[self._index[key]]["text"] += text

    def set(self, key, **fields):
        """Mark a turn (open or finished): a truncation may arrive after the response has ended."""
        index = self._index.get(key)
        if index is not None:
            self.turns[index].update(fields)

    def close_turn(self, key, text=None):
        if key in self._open:
            self._open.discard(key)
            if text is not None:
                self.turns[self._index[key]]["text"] = text

    def drop_turn(self, key):
        if key in self._open:
            self._open.discard(key)
            self.turns[self._index[key]]["text"] = ""

    def tool(self, name, side, ok, summary):
        if len(self.turns) < MAX_TURNS:
            self.turns.append({"role": "tool", "name": name, "side": side, "ok": ok, "summary": summary,
                               "at": clock.real.iso()})

    def finished(self):
        """The turns worth keeping: tools, and spoken turns whose text has arrived (and is not still arriving)."""
        open_ = {self._index[key] for key in self._open}
        return [turn for index, turn in enumerate(self.turns) if turn["role"] == "tool"
                or (index not in open_ and turn["text"].strip())]

    def counts(self):
        done = self.finished()
        return {role: sum(turn["role"] == role for turn in done) for role in ("user", "assistant", "tool")}


def start(record, alive):
    """Insert the call's row (and drop rows past retention). `alive()` is asked inside the same transaction, so a row
    is never written for an account whose deletion has begun. Returns False in that case."""
    stamp = clock.real.now()
    with db.tx() as conn:
        conn.execute("DELETE FROM realtime_calls WHERE started_at<?", (clock.real.iso(stamp - timedelta(days=RETENTION_DAYS)),))
        if not alive():
            return False
        conn.execute("INSERT INTO realtime_calls(id,patient,model,started_at,process_id) VALUES (?,?,?,?,?)",
                     (record.id, record.patient, record.model, clock.real.iso(stamp), PROCESS_ID))
    return True


def save(record, *, outcome=None):
    """Write the finished turns. An UPDATE only: once account deletion has removed the row, nothing comes back."""
    turns = json.dumps(record.finished(), ensure_ascii=False)
    if outcome is None:
        db.connect().execute("UPDATE realtime_calls SET turns=? WHERE id=? AND patient=?", (turns, record.id, record.patient))
    else:
        db.connect().execute("UPDATE realtime_calls SET turns=?, ended_at=?, outcome=? WHERE id=? AND patient=?",
                             (turns, clock.real.iso(), outcome, record.id, record.patient))


def _view(row, *, turns=True):
    # Installed apps write a call into the conversation only when `status` is "ended": an interrupted call says so
    # in `outcome` and is "ended" for them.
    interrupted = row["ended_at"] is None and row["process_id"] != PROCESS_ID
    status = "live" if row["ended_at"] is None and not interrupted else "ended"
    call = {"id": row["id"], "model": row["model"], "started_at": row["started_at"], "ended_at": row["ended_at"],
            "status": status, "outcome": "interrupted" if interrupted else row["outcome"]}
    if turns:
        call["turns"] = json.loads(row["turns"])
    return call


@device_required
async def get_call(request):
    call_id = request.path_params["call_id"]
    row = None
    if len(call_id) <= CALL_ID_CHARS and ids.REQUEST_RE.fullmatch(call_id):
        row = db.connect().execute("SELECT * FROM realtime_calls WHERE id=? AND patient=?",
                                   (call_id, request.state.patient)).fetchone()
    if row is None:
        return respond({"error": "找不到这通电话"}, 404)
    return respond({"call": _view(row)})


@device_required
async def list_calls(request):
    rows = db.connect().execute(
        "SELECT * FROM realtime_calls WHERE patient=? ORDER BY started_at DESC, id DESC LIMIT 10", (request.state.patient,))
    return respond({"calls": [_view(row, turns=False) for row in rows]})


def routes():
    return [Route("/app/v1/realtime/calls", list_calls), Route("/app/v1/realtime/calls/{call_id}", get_call)]
