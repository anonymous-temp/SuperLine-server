"""Regression coverage for phone date context and remaining booking capacity."""
from datetime import date, timedelta

import pytest

from superline import db
from tests.s1_support import DEVICE, PATIENT, call, client, confirm, s1_home


@pytest.mark.parametrize("day,weekday,next_monday,last_line", [
    ("2026-11-21", "六", "11-23 周一（后天、下周一）", "12-04 周五（下下周五）"),
    ("2026-11-22", "日", "11-23 周一（明天、下周一）", "12-05 周六（下下周六）"),
    ("2026-11-23", "一", "11-30 周一（下周一）", "12-06 周日（下周日）"),
])
def test_date_context_from_shanghai_clock(client, wall_clock, day, weekday, next_monday, last_line):
    wall_clock.set(f"{day}T08:00:00+08:00")
    bootstrap = client.get("/app/v1/bootstrap", headers=DEVICE).json()
    assert bootstrap["today"] == bootstrap["clock"]["today"] == day
    lines = bootstrap["clock"]["date_table"]
    assert len(lines) == 14
    assert [line[:5] for line in lines] == [
        (date.fromisoformat(day) + timedelta(days=offset)).strftime("%m-%d") for offset in range(14)
    ]
    assert lines[0] == f"{day[5:]} 周{weekday}（今天、本周{weekday}）"
    assert [line for line in lines if "（下周一）" in line or "、下周一）" in line] == [next_monday]
    assert lines[-1] == last_line
    snapshot = client.get("/app/v1/snapshot", headers=DEVICE).json()
    for result in (snapshot, call(client, "patient_snapshot")["data"],
                   call(client, "health_overview")["data"]["snapshot"]):
        assert result["text"].splitlines()[:16] == [f"现在是 {day} 08:00（星期{weekday}）。", "未来14天日期表", *lines]
        assert result["as_of"].startswith(day)
    assert "日期表" in bootstrap["medical_layer"]["persona"]
    assert bootstrap["assistant"]["persona_prompt"] == bootstrap["medical_layer"]["persona"]


def test_successful_proposal_echoes_each_date_and_weekday(client, wall_clock):
    wall_clock.set("2026-11-21T08:00:00+08:00")
    args = {"request_id": "sdu-two-days", "items": [
        {"service": "lab", "date": "2026-11-23", "time": "07:30"},
        {"service": "lab", "date": "2026-11-24", "time": "07:30"},
    ]}
    receipt = call(client, "booking_propose", args)
    assert receipt["ok"]
    assert "2026-11-23 周一" in receipt["say"] and "2026-11-24 周二" in receipt["say"]
    card = client.get(f"/app/v1/cards/{receipt['card']}", headers=DEVICE).json()
    # An older stored receipt has the dates but no weekday fields.
    conn = db.connect()
    conn.execute(
        """UPDATE write_results SET result_json=json_remove(
            result_json, '$.data.items[0].weekday', '$.data.items[1].weekday'
        ) WHERE patient=? AND request_id=?""",
        (PATIENT, args["request_id"]),
    )
    conn.execute("UPDATE proposals SET items_json=json_remove(items_json, '$[0].weekday', '$[1].weekday') WHERE id=?",
                 (receipt["data"]["proposal_id"],))
    replay = call(client, "booking_propose", args)
    assert replay["duplicate"]
    for reply in (receipt, card, replay):
        assert [(item["date"], item["weekday"]) for item in reply["data"]["items"]] == [
            ("2026-11-23", "周一"), ("2026-11-24", "周二")
        ]


@pytest.mark.parametrize("day,weekday,service,unavailable,extra", [
    ("2026-11-24", "周二", "lab", "08:00", {}),
    ("2026-11-23", "周一", "clinic", "08:30", {"dept": "许蔚"}),
])
def test_alternatives_are_a_subset_after_hold_and_submission(client, wall_clock, day, weekday, service, unavailable, extra):
    wall_clock.set("2026-11-21T08:00:00+08:00")
    item = {"service": service, "date": day, "time": "09:00", **extra}
    params = {"date": day, "services": [service], **extra}
    before = call(client, "sched_constraints", params)
    assert "09:00" in before["data"]["available_times"][service]
    assert (before["data"]["date"], before["data"]["weekday"]) == (day, weekday)
    assert f"{day} {weekday}" in before["say"]
    if service == "lab":
        assert "08:30" not in before["data"]["available_times"][service]
    hold = call(client, "booking_propose", {"request_id": "sdu-hold-slot", "items": [item]})
    assert hold["ok"]
    ref = hold["data"]["proposal_id"]

    for stage in ("held", "booked"):
        if stage == "booked":
            token = confirm(client, ref).json()["confirm_token"]
            submitted = call(client, "booking_submit", {
                "request_id": "sdu-submit-slot", "proposal_id": ref, "confirm_token": token,
            })
            assert submitted["data"]["status"] == "submitted"
        current = call(client, "sched_constraints", params)["data"]["available_times"][service]
        assert "09:00" not in current
        rejected = call(client, "booking_propose", {
            "request_id": f"sdu-reject-{stage}", "items": [{**item, "time": unavailable}],
        })
        assert not rejected["ok"]
        error = rejected["error"]
        assert (error["date"], error["weekday"]) == (day, weekday)
        spoken = date.fromisoformat(day)
        assert f"（{weekday}）" in rejected["say"] and day not in rejected["say"]
        assert any(label in rejected["say"] for label in ("今天", "明天", f"{spoken.month} 月 {spoken.day} 日"))
        same_day = {slot["time"] for slot in error["available_times"] if slot["date"] == day}
        assert same_day and same_day <= set(current)
        for alternate_day in {slot["date"] for slot in error["available_times"]} - {day}:
            slots = call(client, "sched_constraints", {**params, "date": alternate_day})["data"]["available_times"][service]
            assert {slot["time"] for slot in error["available_times"] if slot["date"] == alternate_day} <= set(slots)


def test_snapshot_explains_ambiguous_tomorrow_only_before_five(client, wall_clock):
    for time in ("00:00", "04:59", "05:00"):
        wall_clock.set(f"2026-11-18T{time}:00+08:00")
        lines = client.get("/app/v1/snapshot", headers=DEVICE).json()["text"].splitlines()
        assert lines[0].startswith(f"现在是 2026-11-18 {time}")
        if time < "05:00":
            assert lines[1] == "现在是凌晨。用户说的「明天」可能是指天亮后的今天（11-18）；要定具体哪天的事，拿不准就先问一句是几号。"
            assert lines[2] == "未来14天日期表"
        else:
            assert lines[1] == "未来14天日期表"
