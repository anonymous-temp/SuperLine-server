"""Which thinking setting a managed model request gets when the phone did not choose one.

DeepSeek thinks by default when a request names no setting, and the app sends none: measured 2026-12-02, a one-tap
phone step took 1.0-1.3 s with the default and 0.4-0.5 s with thinking off. Whether thinking pays for itself differs
by what the request is for, so requests are told apart by the tools they offer (a closed list of tool names; the
conversation itself is never read):
  chat    the personal conversation (it can start a phone task)
  task    a step of a phone or browser task
  helper  everything else: titles, summaries, the intent and outcome judgements
The policy is one small JSON file in the service home, read again when it changes, so a setting can be tried on one
account and changed without a restart:
  {"default": {"chat": null, "task": null, "helper": "none", "vision": true},
   "accounts": {"P400123": {"task": "none", "vision": true}}}
Values are DeepSeek's `reasoning_effort` ("none", "low", "high", "max"), or null to leave the request as it came.
`vision` is not about a request: it is what bootstrap tells the app (build 105 and later) about the managed model —
whether to send it screenshots. deepseek-flash has accepted images since 2026-08-21; the app's stock preset says no.
Screenshots are on unless the file turns them off: with them off for every real account, tasks in third-party apps
read only a sparse accessibility tree (owner's phone test, 2026-12-07). No file, or a file that cannot be read,
changes nothing else.
"""
import json
import logging

from ..config import CONFIG

log = logging.getLogger("superline.policy")
EFFORTS = {"none", "low", "high", "max"}
KINDS = ("chat", "task", "helper")
CHAT_TOOL = "delegate_task"
TASK_TOOLS = {"end_not_done", "do_steps", "hand_to_user"}
TASK_PREFIXES = ("phone_", "web_")
_cache = (None, {})


def path():
    return CONFIG.home / "model-policy.json"


def _load():
    global _cache
    try:
        found = path().stat()
        stamp = (found.st_mtime_ns, found.st_size)
    except OSError:
        _cache = (None, {})
        return {}
    if _cache[0] != stamp:
        try:
            doc = json.loads(path().read_text(encoding="utf-8"))
            if not isinstance(doc, dict):
                raise ValueError("the policy is not an object")
        except (OSError, ValueError) as exc:
            log.warning("model policy ignored: %s", exc)
            doc = {}
        _cache = (stamp, doc)
    return _cache[1]


def kind(data):
    """What a request is for, from the names of the tools it offers."""
    names = set()
    for tool in data.get("tools") or []:
        function = tool.get("function") if isinstance(tool, dict) else None
        if isinstance(function, dict) and isinstance(function.get("name"), str):
            names.add(function["name"])
    if CHAT_TOOL in names:
        return "chat"
    if names & TASK_TOOLS or any(name.startswith(TASK_PREFIXES) for name in names):
        return "task"
    return "helper"


def effort(patient, data):
    """The setting to add to this request, or None. A request that names its own setting is left alone."""
    if "reasoning_effort" in data or "thinking" in data:
        return None
    doc = _load()
    what = kind(data)
    for scope in ((doc.get("accounts") or {}).get(patient), doc.get("default")):
        if isinstance(scope, dict) and what in scope:
            value = scope[what]
            return value if value in EFFORTS else None
    return None


def vision(patient):
    """Whether this account's app is told that the managed model takes images."""
    doc = _load()
    for scope in ((doc.get("accounts") or {}).get(patient), doc.get("default")):
        if isinstance(scope, dict) and isinstance(scope.get("vision"), bool):
            return scope["vision"]
    return True
