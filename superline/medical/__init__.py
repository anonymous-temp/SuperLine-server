"""Round 3 bootstrap additions. The device applies the layer as a single switch."""
import os
from functools import cache
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .persona import PERSONA

QUICK_ACTIONS = [
    {"id": "lab_photo", "label": "拍化验单", "action": "camera"},
    {"id": "checkin", "label": "今天打卡", "action": "fill", "text": "今天打卡："},
    {"id": "booking", "label": "约检查", "action": "fill", "text": "帮我约"},
    {"id": "news", "label": "新进展", "action": "send", "text": "最近有什么和我有关的新进展？"},
    {"id": "trials", "label": "找试验", "action": "send", "text": "有没有适合我的临床试验？"},
]
ACCEPT = ["image/jpeg", "image/png", "image/webp", "application/pdf",
          "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "text/plain"]


@cache
def _skills():
    items = []
    for path in sorted(Path(__file__).with_name("skills").glob("*/SKILL.md")):
        header, content = path.read_text(encoding="utf-8").removeprefix("---\n").split("\n---\n", 1)
        fields = dict(line.split(": ", 1) for line in header.splitlines())
        items.append({"name": fields["name"], "description": fields["description"], "content": content.strip()})
    return items


def _tool_groups():
    from ..tools import CATALOGUE

    aliases = {"ledger": "records", "care": "records", "schedule": "booking"}
    groups = {}
    overview = ["patient_snapshot", "health_overview"]
    for tool in CATALOGUE:
        if tool["name"] not in overview:
            group = aliases.get(tool["group"], tool["group"])
            groups.setdefault(group, []).append(tool["name"])
    groups["overview"] = overview
    return groups


def bootstrap_fields(base):
    from ..appapi.auth import PAGES

    voice = urlsplit(os.environ.get("SUPERLINE_VOICE_BASE", "http://43.248.117.249:8454"))
    if (voice.scheme not in {"https", "http"} or not voice.hostname or voice.username is not None
            or voice.query or voice.fragment):
        raise ValueError("SUPERLINE_VOICE_BASE must be an HTTP(S) service base URL")
    path = voice.path.rstrip("/") + "/inputbase/voice-input/"
    ws = "wss" if voice.scheme == "https" else "ws"
    enabled = os.environ.get("SUPERLINE_MEDICAL_LAYER", "on").strip().lower() in {"1", "on", "true", "yes"}
    return {
        "version": 2,
        "medical_layer": {
            "enabled": enabled, "persona": PERSONA, "skills": _skills(), "tool_groups": _tool_groups(),
            "quick_actions": QUICK_ACTIONS, "pages": [{"id": page, "title": title} for page, title in PAGES.items()],
            "push": {"news_daily_max": 1, "quiet_hours": ["22:00", "07:30"]},
            "snapshot_url": base + "/app/v1/snapshot",
        },
        "voice": {
            "realtime_url": urlunsplit((ws, voice.netloc, path + "realtime", "", "")),
            "health_url": urlunsplit((voice.scheme, voice.netloc, path + "health", "", "")),
            "language": "zh-CN", "finish_timeout_s": 30,
        },
        "documents": {"upload_url": base + "/app/v1/uploads", "accept": ACCEPT},
    }
