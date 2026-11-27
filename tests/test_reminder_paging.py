"""Native reminders: today() pages all pending reminders and reminder inbox messages carry the server id."""
from superline import db, profile
from superline.appapi import store
from superline.tools import schedule


def test_today_pages_pending_reminders(tmp_db, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda *a, **k: tmp_db)
    for i in range(12):
        tmp_db.execute("INSERT INTO reminders(patient,at,text,created_at) VALUES ('P000043',?,?, '2026-11-20T08:00:00+08:00')",
                       (f"2026-12-{i + 1:02d}T08:00:00+08:00", f"提醒{i}"))
    first = schedule.today("P000043", {})["data"]
    assert len(first["reminders"]) == 10 and first["next_reminder_cursor"] == 10
    second = schedule.today("P000043", {"reminder_cursor": 10})["data"]
    assert [r["text"] for r in second["reminders"]] == ["提醒10", "提醒11"] and second["next_reminder_cursor"] is None


def test_today_includes_all_pending_bookings_for_its_patient(tmp_db, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda *a, **k: tmp_db)
    patient, other = "P400001", "P400002"
    profile.put(patient, "simulated_hospital", True, "fixture", conn=tmp_db)
    columns = "id,patient,service,date,time,status,created_at"
    stamp = "2026-11-20T08:00:00+08:00"
    ids = [f"booking-{day:02d}" for day in range(1, 13)]
    tmp_db.executemany(f"INSERT INTO bookings({columns}) VALUES (?,?,'lab',?,'07:30','booked',?)",
                       [(identifier, patient, f"2026-12-{day:02d}", stamp) for day, identifier in enumerate(ids, 1)]
                       + [("another-patient", other, "2026-12-01", stamp)])
    result = schedule.today(patient, {})["data"]
    assert [booking["id"] for booking in result["bookings"]] == ids


def test_reminder_messages_carry_the_reminder_id(tmp_db, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda *a, **k: tmp_db)
    rid = tmp_db.execute("INSERT INTO reminders(patient,at,text,created_at) VALUES ('P000043','2020-01-01T08:00:00+08:00','吃药','2020-01-01T07:00:00+08:00')").lastrowid
    store.activate_due(tmp_db, "2026-11-20T09:00:00+08:00")
    other = store.enqueue("P000043", "news", "新进展", "提示", conn=tmp_db)
    messages = store.inbox("P000043", 0)
    reminder = next(m for m in messages if m["kind"] == "reminder")
    assert reminder["reminder_id"] == rid
    assert "reminder_id" not in next(m for m in messages if m["id"] == other)
