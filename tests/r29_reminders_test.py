"""A reminder can repeat daily or weekly, be changed in place and be cancelled (R29).

Seen in the simulated-patient evaluation: a person who asked to move a reminder got a second one set beside the
first, and "every day" could not be set at all.
"""
from superline import appapi, db
from tests.s1_support import DEVICE, PATIENT, call, client, s1_home  # noqa: F401  (fixtures)


def spoken(client, at, wall_clock):
    """Move the clock to `at`, let the scheduler's tick run, and return what the phone is then told."""
    wall_clock.set(at)
    appapi.dispatch_due()
    return [m["speak"] for m in client.get("/app/v1/inbox?wait=0", headers=DEVICE).json()["messages"]]


def pending(patient=PATIENT):
    return [dict(row) for row in db.connect().execute(
        "SELECT id,at,text,repeat_every FROM reminders WHERE patient=? AND fired_at IS NULL ORDER BY at,id", (patient,))]


def test_a_daily_reminder_leaves_its_next_occurrence_when_it_fires(client, wall_clock):  # noqa: F811
    made = call(client, "reminder_set", {"at": "2026-11-18T20:00:00+08:00", "text": "吃降压药", "repeat": "daily",
                                         "request_id": "r29-daily-0001"})
    assert made["ok"] and made["data"]["repeat"] == "daily" and "每天" in made["say"]
    assert spoken(client, "2026-11-18T20:00:30+08:00", wall_clock)[-1] == "吃降压药"
    assert [(row["at"], row["repeat_every"]) for row in pending()] == [("2026-11-19T20:00:00+08:00", "daily")]
    # A server that was away for days fires the missed one once and schedules the first occurrence still ahead.
    spoken(client, "2026-11-22T09:00:00+08:00", wall_clock)
    assert [row["at"] for row in pending()] == ["2026-11-22T20:00:00+08:00"]


def test_a_weekly_reminder_steps_seven_days(client, wall_clock):  # noqa: F811
    call(client, "reminder_set", {"at": "2026-11-18T09:00:00+08:00", "text": "吃甲氨蝶呤", "repeat": "weekly",
                                  "request_id": "r29-weekly-001"})
    spoken(client, "2026-11-18T09:01:00+08:00", wall_clock)
    assert [row["at"] for row in pending()] == ["2026-11-25T09:00:00+08:00"]


def test_changing_a_reminder_keeps_one_reminder(client):  # noqa: F811
    first = call(client, "reminder_set", {"at": "2026-11-19T08:00:00+08:00", "text": "吃药", "request_id": "r29-change-001"})["data"]
    moved = call(client, "reminder_change", {"id": first["id"], "at": "2026-11-19T21:00:00+08:00", "repeat": "daily",
                                             "request_id": "r29-change-002"})
    assert moved["ok"] and moved["data"]["status"] == "changed" and moved["data"]["id"] == first["id"]
    assert moved["data"]["before"]["at"] == "2026-11-19T08:00:00+08:00"
    assert [(row["at"], row["text"], row["repeat_every"]) for row in pending()] == [("2026-11-19T21:00:00+08:00", "吃药", "daily")]
    # The same request replayed is the same answer, and "none" ends the repetition.
    assert call(client, "reminder_change", {"id": first["id"], "at": "2026-11-19T21:00:00+08:00", "repeat": "daily",
                                            "request_id": "r29-change-002"})["data"]["id"] == first["id"]
    once = call(client, "reminder_change", {"id": first["id"], "repeat": "none", "text": "吃降压药", "request_id": "r29-change-003"})
    assert "repeat" not in once["data"] and once["data"]["text"] == "吃降压药"
    listed = call(client, "today")["data"]["reminders"]
    assert listed == [{"id": first["id"], "at": "2026-11-19T21:00:00+08:00", "text": "吃降压药"}]


def test_cancelling_removes_the_reminder_and_an_unknown_id_changes_nothing(client, wall_clock):  # noqa: F811
    keep = call(client, "reminder_set", {"at": "2026-11-19T08:00:00+08:00", "text": "量血压", "request_id": "r29-cancel-001"})["data"]
    drop = call(client, "reminder_set", {"at": "2026-11-19T09:00:00+08:00", "text": "吃药", "repeat": "daily",
                                         "request_id": "r29-cancel-002"})["data"]
    unknown = call(client, "reminder_cancel", {"id": 999999, "request_id": "r29-cancel-003"})
    assert unknown["ok"] and unknown["data"]["status"] == "choose"
    assert [c["id"] for c in unknown["data"]["candidates"]] == [keep["id"], drop["id"]]
    assert call(client, "reminder_change", {"text": "别的", "request_id": "r29-cancel-004"})["data"]["status"] == "choose"
    gone = call(client, "reminder_cancel", {"id": drop["id"], "request_id": "r29-cancel-005"})
    assert gone["data"]["status"] == "cancelled" and gone["data"]["repeat"] == "daily"
    assert [row["id"] for row in pending()] == [keep["id"]]
    # The cancelled one never fires and leaves no next occurrence; the other still does.
    said = spoken(client, "2026-11-19T09:30:00+08:00", wall_clock)
    assert "量血压" in said and "吃药" not in said and pending() == []
    # Another account's reminder cannot be reached by its id.
    other = {"Authorization": "Bearer patient-two"}
    theirs = call(client, "reminder_set", {"at": "2026-11-20T08:00:00+08:00", "text": "复查", "request_id": "r29-cancel-006"}, other)["data"]
    assert call(client, "reminder_cancel", {"id": theirs["id"], "request_id": "r29-cancel-007"})["data"]["status"] == "choose"
    assert [row["id"] for row in pending("P000044")] == [theirs["id"]]


def test_setting_the_same_reminder_again_with_a_repeat_updates_it(client):  # noqa: F811
    args = {"at": "2026-11-19T08:00:00+08:00", "text": "吃药"}
    first = call(client, "reminder_set", {**args, "request_id": "r29-again-0001"})["data"]
    again = call(client, "reminder_set", {**args, "repeat": "daily", "request_id": "r29-again-0002"})
    assert again["data"]["status"] == "repeat_set" and again["data"]["id"] == first["id"]
    assert [row["repeat_every"] for row in pending()] == ["daily"]


def test_the_catalogue_offers_the_reminder_tools_to_the_chat():
    from superline.tools import CATALOGUE

    tools = {tool["name"]: tool for tool in CATALOGUE}
    for name in ("reminder_change", "reminder_cancel"):
        # The app leaves a destructive or confirm-gated tool out of the conversation (PersonalToolRegistry.kindOf).
        assert tools[name]["annotations"] == {"title": tools[name]["title"], "readOnlyHint": False,
                                              "destructiveHint": False, "idempotentHint": True}
    assert tools["reminder_set"]["inputSchema"]["properties"]["repeat"]["enum"] == ["daily", "weekly"]
