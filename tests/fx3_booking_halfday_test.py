"""FX3 item 3: booking a half-day when the urology clinic does not sit then says so and offers the nearest slots."""
import re

import pytest

from superline import profile

from tests.s1_support import call, client, s1_home  # noqa: F401  (fixtures)

@pytest.fixture(autouse=True)
def registered_clinic(client):
    client.portal.call(profile.put, "P000043", "care_team", [{"department": "泌尿外科"}], "test")



@pytest.mark.parametrize("day,weekday,time,half", [
    ("2026-11-24", "周二", "08:30", "上午"),    # r11 tools-slot-full: Tuesday has only an afternoon clinic
    ("2026-11-24", "周二", "10:30", "上午"),
    ("2026-11-23", "周一", "14:00", "下午"),    # Monday has only a morning clinic
    ("2026-11-27", "周五", "15:00", "下午"),
])
def test_no_clinic_that_half_day_is_named_with_the_nearest_slots(client, wall_clock, day, weekday, time, half):
    wall_clock.set("2026-11-23T07:00:00+08:00")
    rejected = call(client, "booking_propose", {"request_id": f"fx3-halfday-{day}-{time}".replace(":", ""),
                                                "items": [{"service": "clinic", "date": day, "time": time}]})
    assert not rejected["ok"]
    error = rejected["error"]
    assert error["closed_reason"] == f"{weekday}{half}泌尿外科不出诊，没有号。"
    assert error["closed_reason"] in rejected["say"] and "约满" not in rejected["say"]
    assert 1 <= len(error["available_times"]) <= 3
    for slot in error["available_times"]:
        assert call(client, "sched_constraints", {"date": slot["date"], "services": ["clinic"]})["data"]["available_times"]["clinic"]


def test_a_named_doctor_in_his_other_half_day_keeps_the_doctor_reason(client, wall_clock):
    wall_clock.set("2026-11-23T07:00:00+08:00")
    # 陈立群 sits on Tuesday afternoons; asking for him on Tuesday morning names the doctor, not the clinic.
    rejected = call(client, "booking_propose", {"request_id": "fx3-doctor-half", "items": [
        {"service": "clinic", "date": "2026-11-24", "time": "08:30", "dept": "陈立群"}]})
    assert not rejected["ok"] and rejected["error"]["closed_reason"] == "这位医生这个时间不出诊。"


def test_schedule_lists_the_regular_slots_of_each_open_service(client, wall_clock):
    wall_clock.set("2026-11-23T07:00:00+08:00")
    data = call(client, "sched_constraints", {"date": "2026-11-24", "services": ["clinic", "lab"]})["data"]
    assert data["services"]["clinic"]["times"] == ["08:30", "09:00", "09:30", "10:00", "10:30", "14:00", "14:30", "15:00"]
    assert data["services"]["lab"]["times"][0] == "07:30"
    assert all(time >= "12:00" for time in data["available_times"]["clinic"])
    closed = call(client, "sched_constraints", {"date": "2026-11-29", "services": ["clinic"]})["data"]
    assert closed["services"]["clinic"]["times"] == [] and closed["services"]["clinic"]["open"] is False


def test_fx5_every_alternative_slot_carries_its_date_in_plain_words(client, wall_clock):
    import re
    wall_clock.set("2026-11-23T07:00:00+08:00")
    rejected = call(client, "booking_propose", {"request_id": "fx5-dated-alternatives", "items": [
        {"service": "clinic", "date": "2026-11-24", "time": "08:30"}]})
    say = rejected["say"]
    assert "最近能约的有：" in say and not re.search(r"\d{4}-\d{2}-\d{2}", say), say
    offered = say.split("最近能约的有：")[1].rstrip("。").split("、")
    assert offered and all(re.fullmatch(r"(?:今天|明天|\d{1,2} 月 \d{1,2} 日) \d{2}:\d{2}", item) for item in offered), offered
    # The requested day itself is written with its date too.
    assert re.match(r"明天（周.）08:30，", say), say


def test_fx5_a_far_day_is_written_as_month_and_day(client, wall_clock):
    wall_clock.set("2026-11-23T07:00:00+08:00")
    rejected = call(client, "booking_propose", {"request_id": "fx5-far-day", "items": [
        {"service": "clinic", "date": "2026-11-27", "time": "15:00"}]})
    assert re.match(r"11 月 27 日（周.）15:00，", rejected["say"]), rejected["say"]
