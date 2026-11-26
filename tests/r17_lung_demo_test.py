"""R17: a second demo patient (lung cancer) gets his own name, persona, quick actions and snapshot readings, and his
hospital report with counts and tumour markers is recorded."""
from superline.medical import demo_lung, profiles
from superline.tools import overview
from tests.s1_support import OPERATOR, call, client, s1_home  # noqa: F401
import json


def test_profiles_name_the_patient_and_his_key_test():
    lung = profiles.persona_for("P500101")
    assert "林叔" in lung and "CEA" in lung and "周叔" not in lung and "PSA" not in lung
    assert profiles.persona_for("P000043").count("周叔") >= 2
    assert "周叔" not in profiles.persona_for("P000044")
    assert profiles.greeting("P500101").startswith("林叔，")
    assert profiles.alias("P000044") == "P000044"


def test_lung_patient_seed_snapshot_and_report(client, s1_home):
    (s1_home / "test-credentials" / "devices.json").write_text(json.dumps({"patient-one": "P000043", "lung-one": "P500101"}))
    seeded = client.post("/admin/demo/lung", headers=OPERATOR)
    assert seeded.status_code == 200 and seeded.json()["seeded"] == 19
    snap = overview.patient_snapshot("P500101")
    assert snap["cea"]["value"] == 4.6 and snap["scales_due"] is None and "pads" not in snap
    assert "CEA（癌胚抗原）" in snap["text"] and "垫片" not in snap["text"] and "问卷" not in snap["text"]
    boot = client.get("/app/v1/bootstrap", headers={"Authorization": "Bearer lung-one"}).json()
    assert boot["patient"]["alias"] == "林叔" and "林叔" in boot["assistant"]["persona_prompt"]
    assert [a["label"] for a in boot["medical_layer"]["quick_actions"]][1] == "调病历"
    body = call(client, "report_import", {
        "hospital": "临江医院", "report_date": "2026-11-17", "title": "肿瘤标志物＋血常规＋肝肾功能", "request_id": "lung-report-0001",
        "items": [{"name": "癌胚抗原", "value": "7.9", "unit": "ng/mL", "ref_range": "0.00–5.00", "flag": "↑"},
                  {"name": "中性粒细胞计数", "value": "1.62", "unit": "×10⁹/L", "ref_range": "1.80–6.30", "flag": "↓"},
                  {"name": "白细胞计数", "value": "3.4", "unit": "10^9/L", "flag": "↓"},
                  {"name": "丙氨酸氨基转移酶", "value": "72", "unit": "U/L", "flag": "↑"},
                  {"name": "肌酐", "value": "81", "unit": "μmol/L"}]}, headers={"Authorization": "Bearer lung-one"})
    assert body["ok"] and body["data"]["recorded"] == 5, body
    cea = next(item for item in body["data"]["items"] if item["name"] == "癌胚抗原")
    assert cea["last"] == 4.6 and cea["last_date"] == "2026-10-27"
