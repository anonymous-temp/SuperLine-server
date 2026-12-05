"""What the person can ask for, as sentences they can tap into the composer (`data/ideas.json`).

The library is data: each sentence carries a scene, the audience it is written for (the patient, a family member
who keeps the record, or both) and a priority. The account's own record picks the audience; nothing here reads
what the person said.
"""
import json
from functools import cache

from .. import profile
from ..config import ROOT
from .auth import device_required, respond


@cache
def library() -> dict:
    return json.loads((ROOT / "data/ideas.json").read_text(encoding="utf-8"))


def audiences(record: dict) -> set[str]:
    if record.get("kept_for"):
        return {"carer", "both"}
    if record.get("condition"):
        return {"patient", "both"}
    return {"patient", "carer", "both"}  # nobody has said yet whose record this is


def for_patient(patient: str) -> dict:
    data = library()
    wanted = audiences(profile.get(patient))
    order = {scene: index for index, scene in enumerate(data["scenes"])}
    items = sorted((item for item in data["items"] if item["audience"] in wanted),
                   key=lambda item: (order[item["scene"]], item["priority"]))
    scenes = [scene for scene in data["scenes"] if any(item["scene"] == scene for item in items)]
    return {"scenes": scenes,
            "items": [{key: item[key] for key in ("id", "scene", "title", "text", "priority")} for item in items]}


@device_required
async def get(request):
    return respond(for_patient(request.state.patient))
