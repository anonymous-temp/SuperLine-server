"""R30: the sentences the person can tap into the composer, chosen by whose record this is."""
import json

from superline import profile
from superline.appapi import ideas
from superline.config import ROOT
from tests.s1_support import DEVICE, PATIENT, client, s1_home  # noqa: F401


def test_library_is_complete_and_plain():
    data = json.loads((ROOT / "data/ideas.json").read_text(encoding="utf-8"))
    assert len(data["scenes"]) == len(set(data["scenes"]))
    ids = [item["id"] for item in data["items"]]
    assert len(ids) == len(set(ids))
    for item in data["items"]:
        assert item["scene"] in data["scenes"]
        assert item["audience"] in {"patient", "carer", "both"}
        assert item["priority"] in {1, 2, 3}
        assert 0 < len(item["title"]) <= 10 and 0 < len(item["text"]) <= 30
    # The simulated hospital is demo data: no sentence names it.
    directory = json.loads((ROOT / "data/hospital/directory.json").read_text(encoding="utf-8"))
    assert not any(directory["name"][:2] in item["text"] for item in data["items"])


def test_unknown_record_sees_everything(client):
    response = client.get("/app/v1/ideas", headers=DEVICE)
    assert response.status_code == 200
    body = response.json()
    assert len(body["items"]) == len(ideas.library()["items"])
    assert body["scenes"] == ideas.library()["scenes"]


def test_family_record_drops_first_person_patient_sentences(client):
    profile.put(PATIENT, "kept_for", "妈妈", "test")
    body = client.get("/app/v1/ideas", headers=DEVICE).json()
    shown = {item["id"] for item in body["items"]}
    library = ideas.library()["items"]
    assert shown == {item["id"] for item in library if item["audience"] in {"carer", "both"}}
    order = [body["scenes"].index(item["scene"]) for item in body["items"]]
    assert order == sorted(order)


def test_own_record_drops_family_sentences(client):
    profile.put(PATIENT, "condition", {"spec_id": "other", "condition_name": "糖尿病"}, "test")
    body = client.get("/app/v1/ideas", headers=DEVICE).json()
    assert all(item["id"] in {x["id"] for x in ideas.library()["items"] if x["audience"] != "carer"}
               for item in body["items"])
    assert any(item["priority"] == 1 for item in body["items"])


def test_needs_a_device(client):
    assert client.get("/app/v1/ideas").status_code == 401
