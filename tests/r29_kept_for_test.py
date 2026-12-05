"""An account's health record can be kept for a family member (R29).

Seen in the simulated-patient evaluation: a son setting the app up for his father was told the record could only be
his own, and the father's illness went into notes; fifteen minutes earlier the same opening had been recorded as the
son's own illness. The record now says whose it is.
"""
from superline import profile
from superline.medical.persona import persona_for
from superline.tools import overview
from tests.s1_support import OTHER, PATIENT, call, client, s1_home  # noqa: F401  (fixtures)

FATHER = {"spec_id": "other", "condition_name": "慢阻肺", "regimen": "每天吸噻托溴铵", "kept_for": "我爸"}


def test_a_carer_records_a_family_members_illness_in_the_record(client):  # noqa: F811
    made = call(client, "condition_record", {**FATHER, "request_id": "r29-kept-0001"})
    assert made["ok"] and made["data"]["kept_for"] == "爸" and "你爸" in made["say"]
    assert profile.kept_for(PATIENT) == "爸" and profile.value(PATIENT, "condition")["condition_name"] == "慢阻肺"
    text = persona_for(PATIENT)
    assert "替家人记的" in text and "你爸" in text and "直接称呼当前说话的人为“你”" in text
    assert not any(word in text.replace("其他", "") for word in ("他", "她"))
    snapshot = overview.patient_snapshot(PATIENT)
    assert snapshot["kept_for"] == "爸" and "病人是你爸" in snapshot["text"] and "你爸的病情：慢阻肺" in snapshot["text"]
    # What the carer relays afterwards is an ordinary entry of that record.
    assert call(client, "ledger_add", {"point": "x_note", "value": "今早血氧 91%", "request_id": "r29-kept-0002"})["ok"]
    # Supplementing the same illness keeps whose record it is, without saying it again.
    more = call(client, "condition_record", {"spec_id": "other", "condition_name": "慢阻肺", "regimen": "每天吸噻托溴铵，喘时加沙丁胺醇",
                                             "request_id": "r29-kept-0003"})
    assert more["data"]["kept_for"] == "爸"


def test_ones_own_record_is_untouched_and_is_not_turned_into_a_relatives(client):  # noqa: F811
    own = call(client, "condition_record", {"spec_id": "other", "condition_name": "2型糖尿病", "request_id": "r29-own-00001"}, OTHER)
    assert own["ok"] and "kept_for" not in own["data"] and own["say"] == "病情已记下。"
    assert "替家人记的" not in persona_for("P000044") and "kept_for" not in overview.patient_snapshot("P000044")
    refused = call(client, "condition_record", {**FATHER, "request_id": "r29-own-00002"}, OTHER)
    assert not refused["ok"] and refused["error"]["code"] == "invalid_argument"
    assert profile.kept_for("P000044") is None and profile.value("P000044", "condition")["condition_name"] == "2型糖尿病"
    # The same illness said again with the relation (the model left it out the first time) is accepted.
    late = call(client, "condition_record", {"spec_id": "other", "condition_name": "2型糖尿病", "kept_for": "妈妈",
                                             "request_id": "r29-own-00003"}, OTHER)
    assert late["ok"] and late["data"]["kept_for"] == "妈妈"


def test_changing_family_member_requires_an_explicit_rebind(client):
    original = {**FATHER, "kept_for": "爸爸", "started_on": "2024-01-01"}
    assert call(client, "condition_record", {**original, "request_id": "family-initial"})["ok"]
    refused = call(client, "condition_record", {"spec_id": "other", "kept_for": "妈妈",
                                               "condition_name": "高血压", "request_id": "family-refused"})
    assert not refused["ok"] and refused["error"]["code"] == "invalid_argument"
    assert profile.kept_for(PATIENT) == "爸爸"
    assert profile.value(PATIENT, "condition")["regimen"] == original["regimen"]
    same = call(client, "condition_record", {"spec_id": "other", "kept_for": "我爸爸", "request_id": "family-same"})
    assert same["ok"] and same["data"]["kept_for"] == "爸爸"
    rebound = call(client, "condition_record", {"spec_id": "other", "kept_for": "妈妈",
                                               "rebind": True, "request_id": "family-rebound"})
    assert rebound["ok"] and rebound["data"] == {**original, "kept_for": "妈妈"}


def test_a_new_condition_name_starts_a_new_regimen(client):
    assert call(client, "condition_record", {**FATHER, "started_on": "2024-01-01", "request_id": "condition-first"})["ok"]
    changed = call(client, "condition_record", {"spec_id": "other", "condition_name": "高血压",
                                               "request_id": "condition-changed"})
    assert changed["ok"] and changed["data"] == {"spec_id": "other", "condition_name": "高血压", "kept_for": "爸"}
