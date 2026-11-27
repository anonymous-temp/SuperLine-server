import json
import re
from datetime import datetime

import numpy as np
import pytest
from starlette.testclient import TestClient

from superline import bus, clock, population
from superline.app import create_app
from superline.config import CONFIG
from superline.integrations import frontier, trials_catalogue
from superline.integrations.base import Unavailable
from superline.population.layout import groups as memberships
from superline.tools import memory, trials
from tests.c2_frontier_test_support import deepseek_transport
from tests.s1_support import DEVICE, OPERATOR, PATIENT, call


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(CONFIG, "home", tmp_path_factory.mktemp("line-home"))
        patch.setattr(CONFIG, "start", "2026-11-18T10:00:00+08:00")
        patch.setattr(clock.real, "now", lambda: datetime(2026, 11, 18, 8, tzinfo=clock.TZ))
        secrets = {"operator.token": "operator-test-token", "devices.json": '{"patient-one":"P000043"}'}
        patch.setattr(CONFIG, "secret", secrets.get)
        frontier.set_llm_transport(deepseek_transport())
        try:
            with TestClient(create_app()) as app:
                yield app
        finally:
            frontier.set_llm_transport(None)


def test_frontier_recent_reads_existing_items_and_real_push_counts(client):
    url = "/api/v1/frontier/recent"
    assert client.get(url).status_code == 401
    items = client.portal.call(frontier.FakeAdapter().recent, None, 100)
    client.portal.call(frontier.upsert_items, items)
    pushed = client.portal.call(frontier.push_cycle, PATIENT)
    item_id = (pushed[0] if pushed else next(
        row for row in client.portal.call(frontier.foryou_view, PATIENT) if row["pushed"]
    ))["item_id"]
    reply = client.get(url, headers=OPERATOR)
    assert reply.status_code == 200
    body = reply.json()
    assert body["server_time"].endswith("+08:00") and body["today"] == str(clock.today())
    ranked = ["fr:a02", "fr:a01", "fr:a03", "fr:a06", "fr:a05", "fr:a04", "fr:a07", "fr:a08"]
    assert {item["item_id"] for item in body["items"]} == set(ranked)
    all_items = client.get(url, params={"limit": 20}, headers=OPERATOR).json()["items"]
    assert all_items == body["items"]
    stored = {item["item_id"]: item for item in items}
    for shown in all_items:
        item = stored[shown["item_id"]]
        assert shown["title"] == item["title"] and shown["source"] == item["source"]
        assert shown["relevant"] > 0
        assert shown["pushed"] == int(item["item_id"] == item_id)
    arrays = population.get_state().arrays
    adt = next(item for item in all_items if item["item_id"] == "fr:a04")
    assert adt["relevant"] == np.count_nonzero(arrays["on_adt"] == 1)
    assert client.get(url, params={"limit": "bad"}, headers=OPERATOR).status_code == 400
    assert client.get(url, params={"limit": 1}, headers=OPERATOR).json()["items"] == body["items"][:1]


def test_trials_catalogue_uses_read_only_population_prescreen(client):
    url = "/api/v1/trials/catalogue"
    assert client.get(url).status_code == 401
    before = max((event["id"] for event in bus.recent(1)), default=0)
    body = client.get(url, headers=OPERATOR).json()
    catalogue = trials_catalogue.all_trials()
    current = population.get_state()
    assert len(body["trials"]) == len(catalogue) == 15
    assert [row["trial_id"] for row in body["trials"]] == [trial["trial_id"] for trial in catalogue]
    broad = {"NCT06511141", "NCT07096596", "NCT06355336"}
    for row, trial in zip(body["trials"], catalogue, strict=True):
        assert row["title"] == trial["title_zh"]
        if trial["criteria_source"] == "title_only" or trial["trial_id"] in broad:
            assert (row["eligible"], row["uncertain"]) == (0, current.n)
            assert row["patients_sample"] == []
            assert all(not groups for groups in row["sample_groups"].values())
            continue
        expected = population.prescreen(trial["criteria"])
        assert (row["eligible"], row["uncertain"]) == (expected["eligible"], expected["uncertain"])
        assert row["patients_sample"] == expected["patients_sample"][:32]
        for mode, groups in row["sample_groups"].items():
            expected_groups = memberships(current.arrays, mode)
            assert groups == [expected_groups[current.index(patient)] for patient in row["patients_sample"]]
    assert not any(event["kind"] == "trial.prescreen" and event["id"] > before for event in bus.recent(200))


def test_phone_what_if_reaches_the_population_stream(client):
    stream = population.get_state().stream
    after = stream.released
    assert call(client, "forecast")["ok"]
    result = call(client, "forecast", {"pfmt_sets_per_day": 3, "reason": "patient prompt"}, headers=DEVICE)
    assert result["ok"] and result["card"]
    stream.flush()
    events = [event for batch in stream.after(after) for event in batch["events"] if event["kind"] == "system.forecast"]
    app_events = [event for event in events if event["source"] == "app"]
    assert len(app_events) == 1
    event = app_events[0]
    assert event["target"] == {"type": "patient", "id": PATIENT}
    assert event["source"] == "app"
    assert event["data"] == {"reason": "what_if", "scenario": {"pfmt_sets_per_day": 3}}


def test_orbit_reads_memory_and_candidate_trials_and_preserves_section_failures(client, monkeypatch):
    text = "我喜欢周四上午复诊"
    result = call(client, "mem_remember", {"text": text, "category": "habit", "request_id": "v3-orbit-memory"})
    assert result["data"]["status"] == "remembered"
    history = call(client, "mem_list")["data"]["groups"]["habit"]
    stored = next(line for line in history if line["text"] == text)
    url = f"/api/v1/patients/{PATIENT}/orbit"
    orbit = client.get(url, headers=OPERATOR).json()
    assert any(line["line_id"] == stored["line_id"] and line["category"] == "habit" for line in orbit["memory"])
    assert orbit["trials"] == trials.orbit_trials(PATIENT) and orbit["trials"]
    assert all("text" not in line for line in orbit["memory"])

    async def unavailable(_patient):
        raise Unavailable("offline")

    monkeypatch.setattr(memory, "orbit_view", unavailable)
    failed = client.get(url, headers=OPERATOR).json()
    assert failed["unavailable"] and failed["unavailable_fields"] == ["memory"]
    assert failed["memory"] == [] and failed["trials"] == orbit["trials"]


def test_main_entry_resolves_the_spatial_module_dependencies(client):
    page = client.get("/line/", params={"k": "operator-test-token"})
    assert page.status_code == 200
    import_map = re.search(r'<script type="importmap">(.+?)</script>', page.text)
    three = json.loads(import_map.group(1))["imports"]["three"]
    for asset in (three, "/static/vendor/three/OrbitControls.js", "/static/line/space/source.js",
                  "/static/line/space/mount.js"):
        reply = client.get(asset)
        assert reply.status_code == 200 and "javascript" in reply.headers["content-type"]


def test_lung_tour_orbit_excludes_prostate_cohort_trials_and_drugs(client):
    from superline import db, ids, wm

    state = population.get_state()
    spec = wm.specs.get("nsclc_egfr_tki")
    index = int(np.flatnonzero((state.arrays["disease"] == spec.code) & ~state.arrays["live"])[0])
    patient = ids.patient(index + 1)

    # A cached detail row from another cohort must not override this synthetic patient's disease spec.
    db.connect().execute(
        """INSERT INTO facts(patient,point,value_json,observed_at,recorded_at,source_kind,source_ref)
           VALUES (?, 'point_2', ?, ?, ?, 'sim', 'population.detail')""",
        (patient, json.dumps(["醋酸戈舍瑞林缓释植入剂"], ensure_ascii=False), "2026-11-17", clock.iso()),
    )
    trail = client.get("/api/v1/tour", params={"patient": patient}, headers=OPERATOR).json()
    assert trail["patient"] == patient and trail["disease"]["id"] == spec.id
    assert "orbit" in {step.get("action") for step in trail["steps"]}
    orbit = client.get(f"/api/v1/patients/{patient}/orbit", headers=OPERATOR).json()
    assert orbit["patient"] == patient
    assert orbit["trials"] == []
    assert [row["name"] for row in orbit["drugs"]] == [row["name"] for row in spec.raw["regimen"]]
    assert orbit["doctors"][0]["dept"] == "肿瘤内科"
    assert orbit["bookings"] == [] and orbit["memory"] == []
    card = client.get(f"/api/v1/patients/{patient}", headers=OPERATOR).json()
    assert "戈舍瑞林" not in json.dumps(card["latest_facts"], ensure_ascii=False)
    assert card["regimen"]["drugs"] == [row["name"] for row in spec.raw["regimen"]]
