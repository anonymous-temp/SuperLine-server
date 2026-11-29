"""Lab and upload acceptance cases from the public release."""
import json
from pathlib import Path

import httpx
import pytest

from superline import auth, lab_flags
from superline.appapi import lab_items, uploads
from superline.config import CONFIG
from tests.s1_support import DEVICE, PATIENT, call, client, s1_home  # noqa: F401
from tests.s89_support import decide, install_upstreams, item, upload
from tests.test_accounts import ENROLL, device


def test_photographed_lab_ocr_through_structuring_and_confirmation(client, monkeypatch, wall_clock):
    wall_clock.set("2026-11-28T08:00:00+08:00")
    text = Path(__file__).with_name("fixtures").joinpath("r21_lab_ocr.txt").read_text()
    suggestions = [item(name, value, unit, date=None) for name, value, unit in [
        ("癌胚抗原(CEA)", "6.8", "ng/mL"), ("细胞角蛋白19片段(CYFRA21-1)", "3.1", "ng/mL"),
        ("神经元特异性烯醇化酶(NSE)", "13.2", "ng/mL"), ("丙氨酸氨基转移酶(ALT)", "64", "U/L"),
        ("天门冬氨酸氨基转移酶(AST)", "38", "U/L"), ("肌酐(Cr)", "79", "μmol/L"),
        ("白细胞计数(WBC)", "3.9", "×10^9/L"), ("血红蛋白(Hb)", "128", "g/L"),
        ("血小板计数(PLT)", "162", "10^9/L"),
    ]]
    install_upstreams(monkeypatch, text=text, items=suggestions, sampling_date="2026-11-20")
    response = upload(client, content=text.encode())
    assert response["writable_count"] == 9
    card = client.get("/app/v1/cards/" + response["card_id"], headers=DEVICE).json()["data"]
    assert all(row["date"] == "2026-11-20" for row in card["items"])
    by_point = {row["point"]: row for row in card["items"]}
    assert [by_point[key]["unit"] for key in ("x_wbc", "x_plt")] == ["×10^9/L", "×10^9/L"]
    assert by_point["x_hgb"]["flag"] == "↓" and by_point["x_hgb"]["flag_source"] == "reference_range"
    assert decide(client, response).json()["receipt"]["written_items"] == 9
    assert call(client, "ledger_query", {"point": "x_hgb"})["data"]["facts"][0]["flag"] == "↓"


@pytest.mark.parametrize("model_date,expected", [
    ("2026-11-17", "2026-11-17"), ("2026-11-1707:42", "2026-11-17"),
    ("2026-02-30", None), ("2026-11-16", None), (None, None),
])
def test_document_date_fills_missing_item_date_when_in_source(model_date, expected):
    text = "2026-11-1707:42\n癌胚抗原 4.6 ng/mL 0-5"
    result, _, entries = lab_items.verified_items(
        text, json.dumps({"sampling_date": model_date, "items": [item("CEA", "4.6", "ng/mL", date=None)]}))
    assert result[0]["date"] == expected and bool(entries) is bool(expected)


@pytest.mark.parametrize("point,unit,key", [
    ("CEA", "ng/mL", "x_cea"), ("癌胚抗原", "ng/mL", "x_cea"),
    ("血红蛋白", "g/L", "x_hgb"), ("hb", "g/L", "x_hgb"),
])
def test_public_account_ledger_add_resolves_lab_names(client, point, unit, key):
    headers = device()
    assert client.post(ENROLL, headers=headers).status_code == 201
    ref_range = "0到5" if key == "x_cea" else "130–175"
    result = call(client, "ledger_add", {"point": point, "value": 7.9, "unit": unit, "ref_range": ref_range,
                                         "observed_at": "2026-11-17", "request_id": "add-by-name"}, headers=headers)
    fact = result["data"]["fact"]
    assert (fact["point"], fact["unit"], fact["flag"], fact["flag_source"]) == (
        key, unit, "↑" if key == "x_cea" else "↓", "reference_range")
    corrected = call(client, "ledger_correct", {"fact_id": fact["id"], "value": 4.6 if key == "x_cea" else 150,
                                               "request_id": "correct-lab"}, headers=headers)
    assert corrected["data"]["fact"]["flag"] == ""


def test_ledger_add_rejects_incompatible_units_and_explains_unknown_names(client):
    args = {"point": "CEA", "value": 7.9, "unit": "mg/mL", "request_id": "wrong-unit"}
    error = call(client, "ledger_add", args)["error"]
    assert error["code"] == "unit_mismatch" and error["expected_unit"] == "ng/mL"
    error = call(client, "ledger_add", {**args, "point": "CEAA", "request_id": "unknown-lab"})["error"]
    assert error["code"] == "invalid_point" and "癌胚抗原" in error["suggestions"] and "mem_remember" in error["message"]


def test_report_computed_flags_and_labelled_fallback_reach_card_and_trajectory(client):
    payload = {"hospital": "检验中心", "report_date": "2026-11-16", "request_id": "lab-report-flags", "items": [
        item("CEA", "4.6", "ng/mL", ref_range="0–5", flag="↑"),
        item("血红蛋白", "128", "g/L", ref_range="130–175", flag="↑"),
        item("AST", "25", "U/L", ref_range="见附页", flag="H"),
    ]}
    result = call(client, "report_import", payload)
    card = client.get("/app/v1/cards/" + result["card"], headers=DEVICE).json()["data"]
    assert card["abnormal"] == ["血红蛋白"]
    assert [row["flag"] for row in card["items"]] == ["", "↓", "↑"]
    assert card["items"][2]["flag_label"] == "↑（报告标注）"
    token = auth.mint_page_token(PATIENT, device_token=DEVICE["Authorization"].split()[1])
    labs = client.get(f"/m/api/trajectory?t={token}&include_peers=0").json()["labs"]
    assert any(row["flag"] == "↓" and "128" in row["detail"] for row in labs)
    assert any(row.get("flag_label") == "↑（报告标注）" for row in labs)


@pytest.mark.parametrize("value,reference,expected", [
    ("7.9", "0–5", "↑"), ("4.6", "0–5", ""), ("5", "<5", "↑"), ("5", "≤5", ""),
    ("<5", "≥5", "↓"), ("≤5", "5–10", ""), (">5", "1–5", "↑"),
])
def test_numeric_reference_ranges_override_report_markers(value, reference, expected):
    assert lab_flags.flag(value, reference, report_flag="↓") == {"flag": expected, "flag_source": "reference_range"}


def test_upload_errors_include_budget_and_specific_file_reasons(client, monkeypatch):
    install_upstreams(monkeypatch)
    monkeypatch.setattr(CONFIG, "model_account_daily_tokens", 0)
    cases = [
        ("report.txt", b"report", "text/plain", 429, "daily_budget_exhausted"),
        ("file.bin", b"data", "application/octet-stream", 400, "unsupported_type"),
        ("photo.jpg", b"broken", "image/jpeg", 400, "unreadable_photo"),
    ]
    for filename, content, mime, status, code in cases:
        result = client.post("/app/v1/uploads", headers=DEVICE, files={"file": (filename, content, mime)})
        assert result.status_code == status and result.json()["reason"] == code
        assert result.json()["message"]
        if status == 429:
            assert "明天会自动恢复" in result.json()["message"]

    monkeypatch.setattr(uploads, "MAX_UPLOAD", 1)
    result = client.post("/app/v1/uploads", headers=DEVICE, files={"file": ("report.txt", b"xx", "text/plain")})
    assert result.status_code == 413 and result.json()["reason"] == "too_large"
    monkeypatch.setattr(uploads, "MAX_UPLOAD", 100)
    monkeypatch.setattr(uploads, "docs_transport", httpx.MockTransport(lambda request: httpx.Response(503)))
    result = client.post("/app/v1/uploads", headers=DEVICE, files={"file": ("report.txt", b"xx", "text/plain")})
    assert result.status_code == 503 and result.json()["reason"] == "ocr_unavailable"


@pytest.mark.parametrize("fixture,day,rows", [
    ("glucose", "2026-11-18", [
        ("GLU", "8.6", "mmol/L", "3.9-6.1", "↑"), ("HbA1c", "7.9", "%", "4.0-6.0", "↑"),
        ("TC", "5.62", "mmol/L", "<5.18", "↑"), ("TG", "1.42", "mmol/L", "<1.70", ""),
        ("HDL-C", "0.98", "mmol/L", ">1.04", "↓"), ("LDL-C", "3.71", "mmol/L", "<3.37", "↑"),
        ("UA", "402", "μmol/L", "155-357", "↑"), ("Cr", "68", "μmol/L", "41-73", ""),
    ]),
    ("thyroid", "2026-11-12", [
        ("TSH", "6.82", "mIU/L", "0.27-4.20", "↑"), ("FT4", "11.9", "pmol/L", "12.0-22.0", "↓"),
        ("FT3", "4.1", "pmol/L", "3.1-6.8", ""), ("TPOAb", "182", "IU/mL", "<34", "↑"),
    ]),
])
def test_varied_lab_reports_write_only_verified_values(client, monkeypatch, wall_clock, fixture, day, rows):
    wall_clock.set("2026-11-28T08:00:00+08:00")
    text = Path(__file__).with_name("fixtures").joinpath(f"r21_lab_{fixture}_ocr.txt").read_text()
    suggestions = [item(name, value, unit, date=None, ref_range=reference) for name, value, unit, reference, _ in rows]
    install_upstreams(monkeypatch, text=text, items=suggestions, sampling_date=None)
    response = upload(client, content=text.encode())
    assert response["writable_count"] == len(rows)
    card = client.get("/app/v1/cards/" + response["card_id"], headers=DEVICE).json()["data"]
    assert [row["date"] for row in card["items"]] == [day] * len(rows)
    assert [row["flag"] for row in card["items"]] == [row[-1] for row in rows]
    if fixture == "glucose":
        assert card["items"][0]["report_flag"] == "H"
    assert decide(client, response).json()["receipt"]["written_items"] == len(rows)


@pytest.mark.parametrize("day", ["2026年11月18日08:12", "2026/11/18", "2026.11.18 08:12", "2026-11-1808:12"])
def test_table_layout_checks_value_in_the_result_column(day):
    text = f"采样日期：{day}\n单位 | 提示 | 结果 | 参考区间 | 检验项目 | 序号\nmIU/L | L | 6.82 | 0.27-4.20 | TSH | 1"
    rows, unmatched, entries = lab_items.verified_items(
        text, json.dumps({"items": [item("TSH", "6.82", "mIU/L"), item("TSH", "4.20", "mIU/L")]}))
    assert entries["2026-11-18"]["x_tsh"]["value"] == 6.82
    assert rows[0]["report_flag"] == "L" and rows[0]["flag"] == "↑"
    assert not (rows + unmatched)[1]["writable"]


def test_ledger_records_vitals_pairs_and_converts_allowlisted_values(client):
    def add(point, value, unit, request_id, **kwargs):
        return call(client, "ledger_add", dict(point=point, value=value, unit=unit, request_id=request_id, **kwargs))

    result = add("血压", "150/95", "mmHg", "blood-pressure")
    assert [(row["point"], row["value"]) for row in result["data"]["facts"]] == [
        ("x_systolic_bp", 150), ("x_diastolic_bp", 95)]
    assert add("血压", "150/95", "mmHg", "blood-pressure")["duplicate"]
    assert add("血压", 150, "mmHg", "single-pressure")["error"]["code"] == "invalid_value"
    assert add("体重", 62.5, "kg", "weight-record")["data"]["fact"]["point"] == "point_47"
    assert add("TSH", 6.82, "mIU/L", "thyroid-record")["data"]["fact"]["point"] == "x_tsh"
    fact = add("随机血糖", 180, "mg/dL", "glucose-by-mass", ref_range="72–108 mg/dL")["data"]["fact"]
    assert (fact["value"], fact["unit"], fact["reference_range"], fact["flag"]) == (10, "mmol/L", "4–6", "↑")
    assert add("血红蛋白", 135, "mg/dL", "ambiguous-unit")["error"]["code"] == "unit_mismatch"
    assert lab_items.suggest_points("TS?", "mmHg") == []
    assert lab_items.suggest_points("CEAA", kind="vital") == []
