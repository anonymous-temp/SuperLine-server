import pytest

from superline import auth, db, ledger
from tests.s1_support import DEVICE, PATIENT, call, client, s1_home  # noqa: F401


@pytest.fixture(autouse=True)
def december(wall_clock):
    wall_clock.set("2026-12-05T09:00:00+08:00")


def add(client, when, request_id, *, point="x_hba1c", value=7.2):
    return call(client, "ledger_add", {
        "point": point, "value": value, "observed_at": when, "request_id": request_id,
    })


def test_month_storage_and_model_readback(client):
    added = add(client, "2026-11", "month-add")
    assert added["ok"], added
    assert "11 月" in added["say"] and "日" not in added["say"]
    assert added["data"]["observed_at"] == "2026-11"
    fact = added["data"]["fact"]
    stored = db.connect().execute(
        "SELECT observed_at, observed_precision FROM facts WHERE id=?", (fact["id"],),
    ).fetchone()
    assert tuple(stored) == ("2026-11-01", "month")
    queried, = call(client, "ledger_query", {"point": "x_hba1c"})["data"]["facts"]
    assert queried == fact
    assert (queried["observed_at"], queried["observed_precision"]) == ("2026-11", "month")
    assert any(item["at"] == "2026-11" and item["data"] == queried
               for item in call(client, "ledger_timeline")["data"]["items"])
    replay = add(client, "2026-11", "month-add")
    assert replay["duplicate"] and replay["data"] == added["data"]


@pytest.mark.parametrize("dates", [("2026-11", "2026-11-01"), ("2026-11-01", "2026-11")])
def test_month_and_first_day_use_distinct_duplicate_keys(client, dates):
    first, second = [add(client, when, f"month-key-{i}")["data"]["fact"] for i, when in enumerate(dates)]
    assert first["id"] != second["id"]
    repeated = add(client, "2026-11", "month-key-repeat")
    assert repeated["data"]["status"] == "already_recorded"
    assert repeated["data"]["existing"]["observed_precision"] == "month"
    assert "日" not in repeated["say"]
    assert {row["observed_precision"] for row in ledger.facts(PATIENT, "x_hba1c")} == {None, "month"}


def test_correction_keeps_month_until_exact_day_is_given(client):
    first = add(client, "2026-11", "month-glucose", point="x_glucose")["data"]["fact"]
    revised = call(client, "ledger_correct", {
        "fact_id": first["id"], "value": 7.4, "request_id": "month-revise",
    })["data"]["fact"]
    assert (revised["observed_at"], revised["observed_precision"]) == ("2026-11", "month")
    assert ledger.facts(PATIENT, "point_409", since="2026-11-01", until="2026-11-01")[0]["observed_precision"] == "month"
    changed = call(client, "ledger_correct", {
        "fact_id": revised["id"], "observed_at": "2026-11-01", "request_id": "month-upgrade",
    })
    fact = changed["data"]["fact"]
    assert (fact["observed_at"], fact["observed_precision"]) == ("2026-11-01", None)
    assert "11 月 1 日" in changed["say"]
    assert ledger.facts(PATIENT, "point_409", since="2026-11-01", until="2026-11-01")[0]["observed_precision"] is None
    month = call(client, "ledger_correct", {
        "fact_id": fact["id"], "observed_at": "2026-10", "request_id": "month-replace",
    })["data"]["fact"]
    assert (month["observed_at"], month["observed_precision"]) == ("2026-10", "month")


def test_current_month_is_allowed_and_future_month_is_refused(client):
    assert add(client, "2026-12", "month-current")["ok"]
    assert add(client, "2027-01", "month-future")["error"]["code"] == "future_observation"
    assert add(client, "2026-13", "month-invalid")["error"]["code"] == "invalid_argument"


def test_trajectory_and_overview_display_month_at_its_known_precision(client):
    assert add(client, "2026-11-01", "month-page-day")["ok"]
    assert add(client, "2026-11", "month-page-month")["ok"]
    token = auth.mint_page_token(PATIENT, device_token=DEVICE["Authorization"].split()[1])
    data = client.get(f"/m/api/trajectory?t={token}&include_peers=0").json()
    assert data["ok"], data
    assert {row["date"] for row in data["labs"] if "糖化血红蛋白" in row["detail"]} == {"2026-11", "2026-11-01"}
    trend = next(row for row in data["lab_trends"] if row["point"] == "x_hba1c")
    assert {row["observed_at"] for row in trend["history"]} == {"2026-11", "2026-11-01"}
    snapshot = call(client, "patient_snapshot")["data"]
    reading = next(row for row in snapshot["readings"] if row["point"] == "x_hba1c")
    assert reading["date"] == "2026-11" and f"2026-11 {reading['label']}" in snapshot["text"]
