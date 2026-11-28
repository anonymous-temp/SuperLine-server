"""The patient, scheduling tools and hospital site share the same directory."""
from pathlib import Path

from superline import db, profile, seeds
from tests.s1_support import DEVICE, OTHER, PATIENT, call, client, s1_home  # noqa: F401


def test_seeded_followup_uses_oncology_in_constraints_rollout_and_confirmation(client):
    client.portal.call(profile.put, PATIENT, "care_team", seeds.load("lung-demo")["profile"]["care_team"], "seed")
    args = {"date": "2026-11-20", "services": ["lab", "clinic"]}
    constraints = call(client, "sched_constraints", args)["data"]
    assert constraints["services"]["clinic"]["doctor_name"] == "沈慧敏"
    assert constraints["services"]["clinic"]["department"] == "肿瘤内科"
    routes = call(client, "sched_rollout", args)["data"]["routes"]
    assert routes
    for route in routes:
        assert route["steps"][1]["doctor_name"] == "沈慧敏"
        assert route["steps"][0]["department"] == "检验科"
    steps = next(route["steps"] for route in routes if route["recommended"])
    proposed = call(client, "booking_propose", {"items": steps, "request_id": "r19-team-seed"})
    assert proposed["ok"]
    card = client.get(f"/app/v1/cards/{proposed['card']}", headers={"Authorization": "Bearer patient-one"}).json()
    clinic = card["data"]["items"][1]
    assert (clinic["department"], clinic["doctor_name"], clinic["place"]) == (
        "肿瘤内科", "沈慧敏", "门诊楼三层肿瘤内科")


def test_no_team_returns_choices_without_holding_any_slot(client):
    args = {"date": "2026-11-20", "services": ["lab", "clinic"]}
    data = call(client, "sched_constraints", args)["data"]
    assert data["available_times"]["clinic"] == []
    choices = data["services"]["clinic"]["clinic_choices"]
    assert {choice["department"] for choice in choices} == {"肿瘤内科", "泌尿外科"}
    result = call(client, "sched_rollout", args)["data"]
    assert result["routes"] == [] and result["clinic_choices"] == choices
    denied = call(client, "booking_propose", {"request_id": "r19-team-unknown", "items": [
        {"service": "lab", "date": args["date"], "time": "07:30"},
        {"service": "clinic", "date": args["date"], "time": "08:30"},
    ]})
    assert not denied["ok"] and denied["error"]["clinic_choices"] == choices
    assert db.connect().execute("SELECT count(*) FROM proposals").fetchone()[0] == 0
    page = client.get("/hospital/book/clinic", headers=DEVICE)
    assert "想约哪个科室" in page.text and "沈慧敏" in page.text
    departments = client.get("/hospital/departments", headers=DEVICE).text
    assert "沈慧敏 主任医师" in departments and "影像科" in departments


def test_imported_team_and_newer_ledger_team_stay_with_patient(client):
    args = {"date": "2026-11-20", "services": ["clinic"]}
    imported = call(client, "report_import", {
        "hospital": "临江医院", "report_date": "2026-11-16", "request_id": "r19-team-report",
        "items": [{"name": "白细胞计数", "value": "5.0", "unit": "×10⁹/L"}],
        "care_team": [{"department": "肿瘤内科", "doctor": "沈慧敏"}],
    })
    assert imported["ok"]
    assert call(client, "sched_constraints", args)["data"]["services"]["clinic"]["doctor_name"] == "沈慧敏"
    assert not call(client, "sched_constraints", args, headers=OTHER)["data"]["available_times"]["clinic"]
    updated = call(client, "ledger_add", {
        "point": "x_care_team", "value": [{"department": "泌尿外科", "doctor": "许蔚"}],
        "observed_at": "2026-11-17", "request_id": "r19-team-ledger",
    })
    assert updated["ok"]
    assert call(client, "sched_constraints", args)["data"]["services"]["clinic"]["doctor_name"] == "许蔚"


def test_hospital_logic_contains_no_department_doctor_or_disease_literals():
    hospital = Path(__file__).resolve().parents[1] / "superline/hospital"
    literals = ("泌尿外科", "肿瘤内科", "检验科", "注射室", "影像科", "门诊楼", "许蔚", "陈立群", "沈慧敏",
                "前列腺", "尿控", "尿失禁", "垫片", "曲普瑞林", "PSA", "雄激素", "肺癌", "奥希替尼")
    findings = [(path.name, literal) for path in hospital.glob("*.py")
                for literal in literals if literal in path.read_text(encoding="utf-8")]
    assert not findings


def test_personal_frontier_keeps_other_diseases_out_even_with_a_cached_push(client, monkeypatch):
    from superline import clock
    from tests.c2_frontier_test_support import deepseek_transport


    from superline.integrations import frontier
    from tests.s1_support import DEVICE

    monkeypatch.setattr(frontier, "_llm_transport", deepseek_transport())
    client.portal.call(profile.put, PATIENT, "forecast_spec", "nsclc_egfr_tki", "seed")
    client.portal.call(profile.put, "P000044", "forecast_spec", "prostate_post_rp", "seed")
    fixtures = client.portal.call(frontier.FakeAdapter().recent, None, 20)
    frontier.upsert_items(fixtures)
    frontier.upsert_items([{
        "item_id": "fr:r19-tagged", "title": "前列腺癌随访", "summary": "公开来源报道",
        "published_at": clock.real.iso(), "url": "https://example.test/r19-tagged", "tags": ["prostatic-neoplasms"],
    }])
    db.connect().execute("INSERT INTO frontier_pushes(patient,item_id,pushed_at) VALUES(?,?,?)",
                         (PATIENT, "fr:r19-tagged", clock.real.iso()))
    assert frontier.foryou_view(PATIENT) == []
    lung = call(client, "news_for_me", headers=DEVICE)["data"]["items"]
    prostate = call(client, "news_for_me", headers=OTHER)["data"]["items"]
    assert any("肺结节" in item["title"] for item in lung)
    assert all("前列腺" not in item["title"] for item in lung)
    assert any("前列腺" in item["title"] for item in prostate)
    assert all("肺结节" not in item["title"] for item in prostate)


def test_frontier_groups_exact_story_ids_without_conflating_similar_headlines():
    from superline.integrations import frontier

    first = {"item_id": "fr:r19-1", "title": "一项多中心随机试验报告十二个月生存结果",
             "url": "https://example.test/r19-1", "event_id": "91"}
    separate = {"item_id": "fr:r19-2", "title": "一项多中心随机试验报告二十四个月生存结果",
                "url": "https://example.test/r19-2", "event_id": "92"}
    syndicated = {"item_id": "fr:r19-3", "title": "研究机构发布一年随访结果",
                  "url": "https://example.test/r19-3", "event_id": "91"}
    assert [(item["item_id"], item["related_ids"]) for item in frontier._patient_news(
        [first, separate, syndicated], None)] == [("fr:r19-1", ["fr:r19-3"]), ("fr:r19-2", [])]
