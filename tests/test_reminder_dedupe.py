"""The same reminder set twice with different request ids is stored once."""
from tests.s1_support import call, client, s1_home  # noqa: F401  (fixtures)


def test_reminder_set_twice_is_stored_once(client):  # noqa: F811
    args = {"at": "2026-11-25T22:00:00+08:00", "text": "今晚 10 点后禁食，明早空腹抽血"}
    a = call(client, "reminder_set", {**args, "request_id": "rem-test-000001"})
    b = call(client, "reminder_set", {**args, "text": "今晚10点后禁食，明早空腹抽血", "request_id": "rem-test-000002"})
    assert a["ok"] and b["ok"]
    assert b["data"].get("status") == "already_set" and b["data"]["id"] == a["data"]["id"]
