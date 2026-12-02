"""The server's tools in a call: which are offered, how the relay fills what belongs to it, how a result is spoken of.

A call runs a tool through the MCP handler path (`tools.call_tool`): the same validation, feature checks, audit row,
request-id replay for writes and per-request lock as a tool the chat calls.

Which tools: decided by each tool's own annotations, as the app decides for the chat (`PersonalToolRegistry.kindOf`):
read-only tools and plain writes; nothing destructive, open-world or needing a confirmation card. Left out by name are
the submissions that keep their native confirmation card (`booking_submit`, `trial_match_start`), the hospital booking
proposal whose card is answered in the chat, and the two that work on a document the chat holds (`doc_recognize`,
`report_import`).
"""
from __future__ import annotations

import copy
import hashlib
import json
import uuid

EXCLUDED = frozenset({"booking_submit", "trial_match_start", "booking_propose", "doc_recognize", "report_import"})
READ_REASON = "SuperLine 通话中查询所需资料"
WRITE_REASON = "SuperLine 通话中按本人的话办理"
# What a function_call_output may hold. Bailian's realtime context is smaller than the chat model's 1M window; a
# long result (a web page) is shortened field by field, keeping its structure (`next_start` survives).
OUTPUT_CHARS = 6000
SUMMARY_CHARS = 200
SCHEMA_KEYS = {"type", "description", "enum", "items", "properties", "required", "minimum", "maximum",
               "minLength", "maxLength", "minItems", "maxItems", "pattern", "default"}


def kind(spec):
    """'read', 'write' or None (not offered in a call), from the tool's annotations."""
    notes = spec.get("annotations", {})
    if spec["name"] in EXCLUDED or notes.get("x-superline-confirm") or notes.get("destructiveHint") or notes.get("openWorldHint"):
        return None
    return {True: "read", False: "write"}.get(notes.get("readOnlyHint"))


def offered(patient):
    """{name: catalogue spec} of the tools this person's call offers (the catalogue already applies care-plan features)."""
    from ..tools import catalogue

    return {spec["name"]: spec for spec in catalogue(patient) if kind(spec)}


def owned(spec):
    """Arguments the relay fills, never the model: a write's request id, and the person's own words where a write
    keeps them (`source_text`)."""
    properties = spec["inputSchema"].get("properties", {})
    if kind(spec) != "write":
        return set()
    return {name for name in ("request_id", "source_text") if name in properties}


def _clean(schema):
    if not isinstance(schema, dict):
        return {}
    out = {key: value for key, value in schema.items() if key in SCHEMA_KEYS and key not in {"properties", "items"}}
    if isinstance(schema.get("properties"), dict):
        out["properties"] = {key: _clean(value) for key, value in schema["properties"].items()}
    if isinstance(schema.get("items"), dict):
        out["items"] = _clean(schema["items"])
    return out


def model_spec(spec):
    """The function the model sees: the catalogue's description and a plain JSON schema without the relay's arguments.

    Kept to the common JSON Schema subset (types, enums, bounds, required); `oneOf` and `additionalProperties` are left
    out because Bailian's function schema support beyond that was not measured."""
    parameters = _clean(copy.deepcopy(spec["inputSchema"]))
    hidden = owned(spec)
    parameters["properties"] = {key: value for key, value in parameters.get("properties", {}).items() if key not in hidden}
    if "required" in parameters:
        parameters["required"] = [key for key in parameters["required"] if key not in hidden]
    parameters["type"] = "object"
    return {"type": "function", "name": spec["name"], "description": spec.get("description", ""), "parameters": parameters}


def java_name_uuid(data: bytes) -> uuid.UUID:
    """Java's `UUID.nameUUIDFromBytes` (MD5, version 3), which the app uses for its write request ids."""
    return uuid.UUID(bytes=hashlib.md5(data).digest(), version=3)


def request_id(call_id, turn, name, business):
    """A write's request id in a call: `pv-` + the name UUID of [call:<call id>:<turn>, tool, sorted arguments].

    The app derives the chat's ids the same way from the person's message (`pw-`, `PersonalToolRegistry`); here the
    person's turn is the input audio item the model answered. The same write asked twice in one turn is one write
    (the server replays the first result); the same words in another turn or another call are a new write."""
    identity = [f"call:{call_id}:{turn}", name, business]
    data = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return "pv-" + str(java_name_uuid(data.encode("utf-8")))


def arguments(spec, raw, *, words, call_id, turn):
    """The arguments the relay passes to `tools.call_tool` for the model's raw arguments."""
    properties = spec["inputSchema"].get("properties", {})
    hidden = owned(spec)
    args = {key: value for key, value in raw.items() if key not in hidden and (key != "reason" or "reason" in properties)}
    if kind(spec) == "read":
        return {**args, "reason": READ_REASON}
    if "source_text" in hidden and words:
        limit = properties["source_text"].get("maxLength")
        args["source_text"] = words if limit is None else words[:limit]
    args["request_id"] = request_id(call_id, turn, spec["name"], dict(args))
    if "reason" not in properties:
        args["reason"] = WRITE_REASON
    return args


def _longest_string(value, path=()):
    best = (0, None)
    if isinstance(value, str):
        return len(value), path
    items = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    for key, item in items:
        found = _longest_string(item, (*path, key))
        if found[0] > best[0]:
            best = found
    return best


def model_output(result, limit=OUTPUT_CHARS):
    """The function_call_output text: the same model-facing envelope the MCP call returns, shortened to `limit`
    characters by cutting its longest text fields when needed (marked `truncated`)."""
    text = result["content"][0]["text"]
    if len(text) <= limit:
        return text
    body = json.loads(text)
    for _ in range(50):
        size, path = _longest_string(body)
        excess = len(json.dumps(body, ensure_ascii=False, separators=(",", ":"))) - limit + 32
        if path is None or excess <= 0 or size <= 40:
            break
        holder = body
        for key in path[:-1]:
            holder = holder[key]
        holder[path[-1]] = holder[path[-1]][:max(20, size - excess)] + "…"
    body["truncated"] = True
    shortened = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return shortened if len(shortened) <= limit + 64 else shortened[:limit]


def summary(result):
    """(ok, one plain line) for the call's transcript: the tool's own `say`, or its error message."""
    body = result.get("structuredContent") or {}
    ok = bool(body.get("ok"))
    error = body.get("error") if isinstance(body.get("error"), dict) else {}
    line = body.get("say") if isinstance(body.get("say"), str) else error.get("message") if ok is False else None
    return ok, (line or ("已完成" if ok else "没办成"))[:SUMMARY_CHARS]


async def run(connection, name, args):
    """Run one server tool for the call's person through the MCP path. `connection` carries `state.patient`,
    `state.device_token` and `app.state` (the call's WebSocket does)."""
    from ..tools import call_tool

    return await call_tool(connection, {"name": name, "arguments": args})
