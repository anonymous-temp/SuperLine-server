"""A note the person gave in their own words can be taken back (R29).

Seen in the simulated-patient evaluation: an allergy had been kept as a ledger note; asked to delete it, the assistant
could only mark it void, said it could not be deleted, and the person stopped trusting the record.
"""
from tests.s1_support import OTHER, call, client, s1_home  # noqa: F401  (fixtures)


def test_a_note_is_withdrawn_and_leaves_the_record(client):  # noqa: F811
    note = call(client, "ledger_add", {"point": "x_note", "value": "对头孢过敏", "request_id": "r29-note-00001"})["data"]["fact"]
    kept = call(client, "ledger_add", {"point": "x_note", "value": "每天早上空腹吃优甲乐 100 微克", "request_id": "r29-note-00002"})["data"]["fact"]
    gone = call(client, "ledger_correct", {"fact_id": note["id"], "withdraw": True, "request_id": "r29-note-00003"})
    assert gone["ok"] and gone["data"]["status"] == "withdrawn" and gone["data"]["withdrawn"]["value"] == "对头孢过敏"
    assert "撤掉了" in gone["say"]
    left = call(client, "ledger_query", {"point": "x_note"})["data"]
    assert "头孢" not in str(left) and "优甲乐" in str(left)
    assert "头孢" not in str(call(client, "ledger_timeline", {})["data"])
    # Withdrawn once is withdrawn: the same request replays, a new one finds nothing to withdraw.
    assert call(client, "ledger_correct", {"fact_id": note["id"], "withdraw": True, "request_id": "r29-note-00003"})["ok"]
    again = call(client, "ledger_correct", {"fact_id": note["id"], "withdraw": True, "request_id": "r29-note-00004"})
    assert not again["ok"] and again["error"]["code"] == "not_found"
    # Another account cannot withdraw it, and the note that was kept is untouched.
    theirs = call(client, "ledger_correct", {"fact_id": kept["id"], "withdraw": True, "request_id": "r29-note-00005"}, OTHER)
    assert not theirs["ok"] and theirs["error"]["code"] == "not_found"


def test_a_measurement_is_corrected_not_withdrawn(client):  # noqa: F811
    weight = call(client, "ledger_add", {"point": "体重", "value": 66, "request_id": "r29-note-00006"})["data"]["fact"]
    refused = call(client, "ledger_correct", {"fact_id": weight["id"], "withdraw": True, "request_id": "r29-note-00007"})
    assert not refused["ok"] and refused["error"]["code"] == "invalid_argument"
    fixed = call(client, "ledger_correct", {"fact_id": weight["id"], "value": 65, "request_id": "r29-note-00008"})
    assert fixed["ok"] and fixed["data"]["fact"]["value"] == 65
