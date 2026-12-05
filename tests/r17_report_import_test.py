"""R17: a whole report read from the hospital's own app is recorded in one call and answered with a comparison card."""
from superline import db
from tests.s1_support import DEVICE, PATIENT, call, client, s1_home  # noqa: F401

REPORT = {
    "hospital": "临江医院", "report_date": "2026-11-17", "title": "术后复查：PSA＋睾酮＋生化＋血脂",
    "items": [
        {"name": "总前列腺特异抗原", "value": "0.02", "unit": "ng/mL", "ref_range": "0.00–4.00", "flag": ""},
        {"name": "睾酮", "value": "0.55", "unit": "nmol/L", "ref_range": "8.64–29.00", "flag": "↓"},
        {"name": "空腹血糖", "value": "7.12", "unit": "mmol/L", "ref_range": "3.90–6.10", "flag": "↑"},
        {"name": "糖化血红蛋白", "value": "6.6", "unit": "%", "ref_range": "4.0–6.0", "flag": "↑"},
        {"name": "低密度脂蛋白胆固醇", "value": "4.02", "unit": "mmol/L", "ref_range": "0.00–3.40", "flag": "↑"},
        {"name": "同型半胱氨酸", "value": "12.8", "unit": "μmol/L", "ref_range": "0–15"},
        {"name": "游离前列腺特异抗原", "value": "<0.01", "unit": "ng/mL"},
    ],
    "request_id": "report-import-0001",
}


def card(client, card_id):
    response = client.get(f"/app/v1/cards/{card_id}", headers=DEVICE)
    assert response.status_code == 200, response.text
    return response.json()


def test_report_is_recorded_once_with_history_and_reasons(client):
    body = call(client, "report_import", REPORT)
    assert body["ok"], body
    data = body["data"]
    assert data["status"] == "written" and data["recorded"] == 5
    skipped = {item["name"]: item["reason"] for item in data["skipped"]}
    assert skipped == {"同型半胱氨酸": "unknown_point", "游离前列腺特异抗原": "qualified_value"}
    assert "记下了 5 项" in body["say"]
    stored = {row["point"]: row["value_json"] for row in db.connect().execute(
        "SELECT point,value_json FROM facts WHERE patient=? AND observed_at LIKE '2026-11-17%' AND source_kind='sim_hospital'",
        (PATIENT,))}
    assert stored["x_tpsa"] == "0.02" and stored["x_hba1c"] == "6.6" and stored["point_409"] == "7.12"
    shown = card(client, body["card"])
    assert shown["type"] == "lab.diff" and shown["data"]["source_label"] == "临江医院"
    rows = {row["name"]: row for row in shown["data"]["items"]}
    psa = rows["总前列腺特异抗原"]
    assert psa["recorded"] and psa["flag"] == "" and psa["last"] == 0.03 and psa["last_date"] == "2026-11-13"
    assert [point["value"] for point in psa["history"]][-2:] == [0.09, 0.03]
    assert all(point["date"] < "2026-11-17" for point in psa["history"])
    glucose = rows["空腹血糖"]
    assert glucose["flag"] == "↑" and glucose["history"][-1]["value"] == 6.24
    assert rows["同型半胱氨酸"]["recorded"] is False and "history" not in rows["同型半胱氨酸"]

    again = call(client, "report_import", {**REPORT, "request_id": "report-import-0002"})
    assert again["data"]["status"] == "already_recorded" and again["data"]["recorded"] == 0
    assert "之前记过了" in again["say"]


def test_future_report_is_refused(client):
    body = call(client, "report_import", {**REPORT, "report_date": "2026-12-30", "request_id": "report-import-0003"})
    assert not body["ok"] and body["error"]["code"] == "invalid_argument"


def test_report_with_a_same_day_overlap_records_the_new_items(client):
    first = call(client, "report_import", {**REPORT, "items": REPORT["items"][:1]})
    assert first["data"]["recorded"] == 1
    args = {**REPORT, "items": REPORT["items"][:3], "request_id": "report-partial-0001"}
    second = call(client, "report_import", args)
    assert second["data"]["recorded"] == 2
    assert second["data"]["skipped"] == [{"name": REPORT["items"][0]["name"], "reason": "already_recorded"}]
    assert [row["recorded"] for row in second["data"]["items"]] == [False, True, True]
    assert "记下了 2 项，1 项之前记过" in second["say"]
    shown = card(client, second["card"])["data"]
    assert shown["recorded"] == 2 and shown["items"][0]["reason"] == "already_recorded"
    repeat = call(client, "report_import", args)
    assert repeat["data"] == second["data"] and repeat["card"] == second["card"]
