"""Round 3 bootstrap additions. The device applies the layer as a single switch."""
import os
from functools import cache
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .persona import PERSONA

# Generic actions every patient gets; a patient's own list is a profile record (seed data).
QUICK_ACTIONS = [
    {"id": "lab_photo", "label": "拍化验单", "action": "camera"},
    {"id": "booking", "label": "约检查", "action": "fill", "text": "帮我约"},
    {"id": "news", "label": "新进展", "action": "send", "text": "最近有什么和我有关的新进展？"},
    {"id": "trials", "label": "找试验", "action": "send", "text": "有没有适合我的临床试验？"},
]



@cache
def _skills():
    items = []
    for path in sorted(Path(__file__).with_name("skills").glob("*/SKILL.md")):
        header, content = path.read_text(encoding="utf-8").removeprefix("---\n").split("\n---\n", 1)
        fields = dict(line.split(": ", 1) for line in header.splitlines())
        items.append({"name": fields["name"], "description": fields["description"], "content": content.strip()})
    return items


def _tool_groups(patient):
    from ..tools import catalogue

    aliases = {"ledger": "records", "care": "records", "schedule": "booking"}
    groups = {}
    overview = ["patient_snapshot", "health_overview"]
    for tool in catalogue(patient):
        if tool["name"] not in overview:
            group = aliases.get(tool["group"], tool["group"])
            groups.setdefault(group, []).append(tool["name"])
    groups["overview"] = overview
    return groups


def bootstrap_fields(base, patient=None):
    from ..recognition import finish_timeout_s
    from ..wm import care_plan, specs
    from ..appapi.auth import PAGES
    from ..appapi.uploads import ACCEPT

    voice = urlsplit(os.environ.get("SUPERLINE_VOICE_BASE", base))
    if (voice.scheme not in {"https", "http"} or not voice.hostname or voice.username is not None
            or voice.query or voice.fragment):
        raise ValueError("SUPERLINE_VOICE_BASE must be an HTTP(S) service base URL")
    path = voice.path.rstrip("/") + "/inputbase/voice-input/"
    ws = "wss" if voice.scheme == "https" else "ws"
    enabled = os.environ.get("SUPERLINE_MEDICAL_LAYER", "on").strip().lower() in {"1", "on", "true", "yes"}
    plan = care_plan(patient)
    restricted = {skill for spec in specs.specs() for skill in spec.raw.get("care", {}).get("skills", ())}
    skills = [skill for skill in _skills() if skill["name"] not in restricted or skill["name"] in plan.get("skills", ())]
    return {
        "version": 2,
        "medical_layer": {
            "enabled": enabled, "persona": PERSONA, "skills": skills, "tool_groups": _tool_groups(patient),
            "quick_actions": QUICK_ACTIONS, "pages": [{"id": page, "title": title} for page, title in PAGES.items()],
            "push": {"news_daily_max": 1, "quiet_hours": ["22:00", "07:30"]},
            "snapshot_url": base + "/app/v1/snapshot",
        },
        "voice": {
            "realtime_url": urlunsplit((ws, voice.netloc, path + "realtime", "", "")),
            "health_url": urlunsplit((voice.scheme, voice.netloc, path + "health", "", "")),
            "language": "zh-CN", "finish_timeout_s": finish_timeout_s(),
        },
        "documents": {"upload_url": base + "/app/v1/uploads", "accept": ACCEPT},
    }
