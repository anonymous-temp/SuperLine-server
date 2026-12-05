"""Device and MCP acceptance tests with in-process upstreams."""
import asyncio
import re
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import httpx

from superline import clock, db, ledger, proxy
from superline.appapi import uploads
from superline.tools import memory_mirror, overview
from tests.s1_support import DEVICE, OTHER, PATIENT, call, client, rpc, s1_home
from tests.s89_support import DATE, REPORT, decide, install_upstreams, item, png, upload


def test_upload_png_uses_ocr_model_and_returns_confirm_card(client, monkeypatch):
    requests = install_upstreams(monkeypatch)
    start = time.perf_counter()
    result = upload(client, "report.png", png(), "image/png")
    assert (time.perf_counter() - start) < 10
    assert 0 <= result["elapsed_ms"] <= 10000
    outbound = requests[0].content
    assert b"application/pdf" in outbound and re.search(rb'filename="report-[0-9a-f]{32}\.pdf"', outbound)
    assert b"/Count 1" in outbound and b"/SMask" in outbound and b"/Width 2 /Height 1" in outbound
    assert [entry["value"] for entry in result["items"]] == ["0.040", "12.5", "<0.3", "6.30"]
    assert [entry["value"] for entry in result["unmatched"]] == ["0.04", "0.3", "99.3"]
    assert [entry.get("point") for entry in result["items"]] == ["x_tpsa", None, "x_testosterone", "x_glucose"]
    path = "/app/v1/cards/" + result["card_id"]
    card = client.get(path, headers=DEVICE).json()
    assert card["type"] == "confirm.labs" and card["card_id"] == result["card_id"]
    assert card["data"]["items"] == result["items"]
    assert card["data"]["source"] == {"file_name": "化验单照片（11-18 08:00）", "pages": 1}
    assert client.get(path, headers=OTHER).status_code == 404
    assert not [f for f in ledger.facts(PATIENT) if f["source_ref"] == result["doc_id"]]


def test_lab_decision_is_patient_bound_terminal_and_replayable(client, monkeypatch):
    requests = install_upstreams(monkeypatch)
    result = upload(client)
    assert REPORT.encode() in requests[0].content
    assert decide(client, result, headers={}).status_code == 401
    assert decide(client, result, headers=OTHER).status_code == 404
    preview = call(client, "doc_recognize", {"doc_id": result["doc_id"], "commit": True})
    assert preview["cards"] == [result["card_id"]]
    assert not [f for f in ledger.facts(PATIENT) if f["source_ref"] == result["doc_id"]]
    assert not preview["data"].get("confirm_token")
    first = decide(client, result, request_id="labs-test-0001").json()
    assert first["receipt"]["written"] == 4
    assert len(set(first["receipt"]["fact_ids"])) == 4
    assert ledger.latest(PATIENT, "x_tpsa")["value"] == 0.04
    assert ledger.latest(PATIENT, "point_409")["value"] == 6.30
    assert decide(client, result, request_id="labs-test-0001").json()["receipt"] == first["receipt"]
    assert decide(client, result, "decline", "labs-test-0001").status_code == 400
    again = upload(client, "same-bytes.txt")
    assert again["proposal_id"] == result["proposal_id"] and len(requests) == 2
    assert decide(client, again).json()["receipt"] == first["receipt"]
    distinct = upload(client, content=REPORT.encode() + b"\n")
    assert decide(client, distinct).json()["receipt"] == {"written": 0, "written_items": 0, "derived_facts": 0, "fact_ids": []}

    declined = upload(client, content=REPORT.encode() + b"\n\n")
    assert decide(client, declined, "decline").json()["receipt"] == {"written": 0, "written_items": 0, "derived_facts": 0, "fact_ids": []}
    assert decide(client, declined).status_code == 403
    assert not [f for f in ledger.facts(PATIENT) if f["source_ref"] == declined["doc_id"]]


def test_parallel_lab_upload_and_confirm_persist_one_receipt(client, monkeypatch):
    requests = install_upstreams(monkeypatch, delay=0.02)
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: upload(client), range(2)))
        assert len(requests) == 2 and results[0]["doc_id"] == results[1]["doc_id"]
        receipts = list(workers.map(lambda result: decide(client, result).json()["receipt"], results))
    assert receipts[0] == receipts[1] and receipts[0]["written"] == 4


def test_ocr_and_model_timeouts_are_independent(client, monkeypatch):
    requests = install_upstreams(monkeypatch, delay=0.1)
    files = {"file": ("report.txt", REPORT.encode(), "text/plain")}
    monkeypatch.setenv("SUPERLINE_DOCS_TIMEOUT_S", "0.01")
    response = client.post("/app/v1/uploads", headers=DEVICE, files=files)
    assert response.status_code == 503 and response.json()["error"]["reason"] == "ocr_timeout"
    assert len(requests) == 1

    async def slow_model(request):
        await asyncio.sleep(0.1)
        return httpx.Response(500)

    monkeypatch.setenv("SUPERLINE_DOCS_TIMEOUT_S", "1")
    monkeypatch.setenv("SUPERLINE_LAB_MODEL_TIMEOUT_S", "0.01")
    monkeypatch.setattr(proxy, "transport", httpx.MockTransport(slow_model))
    response = client.post("/app/v1/uploads", headers=DEVICE, files=files)
    assert response.status_code == 503 and response.json()["error"]["reason"] == "model_timeout"
    assert len(requests) == 2
    assert not db.connect().execute("SELECT 1 FROM uploads WHERE patient=?", (PATIENT,)).fetchone()


def test_snapshot_and_overview_read_dated_local_sources(client, monkeypatch):
    now = datetime.fromisoformat("2026-11-18T08:00:00+08:00")
    monkeypatch.setattr(overview, "phone_now", lambda: now)
    db.connect().execute("DELETE FROM facts WHERE patient=? AND point='x_pads'", (PATIENT,))
    for point, value, day, source in [
        ("x_pads", 2, "2026-11-17", "checkin"),
        ("x_pads", 3, "2026-11-15", "checkin"),
        ("x_tpsa", 0.03, "2026-11-13", "lab"),
        ("x_testosterone", 0.4, "2026-11-13", "lab"),
        ("point_631", 4, "2026-11-09", "scale"),
        ("point_631", 6, "2026-11-02", "scale"),
        ("x_symptom", "注射后潮热", "2026-11-16", "checkin"),
        ("x_injection", "曲普瑞林，已注射", "2026-11-03", "medication"),
    ]:
        ledger.add_fact(PATIENT, point, value, day, source)
    db.connect().execute(
        "INSERT INTO bookings(id,patient,service,date,time,status,created_at) VALUES(?,?,?,?,?,?,?)",
        ("b-s89", PATIENT, "lab", "2026-11-19", "07:30", "booked", clock.iso(now)),
    )
    db.connect().execute(
        "INSERT INTO trial_runs(job_id,patient,trial_id,status,result_json,started_at,finished_at) VALUES(?,?,?,?,?,?,?)",
        ("tm-s89", PATIENT, "NCT04972669", "done", '{"verdict":"ineligible"}',
         "2026-11-15T10:00:00+08:00", "2026-11-16T10:00:00+08:00"),
    )
    memory_mirror.change(PATIENT, line={"line_id": "mem:s89", "text": "叫我周叔", "category": "about",
                                          "created_at": "2026-11-14T10:00:00+08:00"})
    memory_mirror.change(PATIENT, line={"line_id": "mem:s890", "text": "喜欢散步", "category": "habit",
                                          "created_at": "2026-11-15T10:00:00+08:00"})
    from superline import profile

    profile.put(PATIENT, "address_as", "何叔", "test")
    profile.put(PATIENT, "injection", {"every_days": 84, "drug": "曲普瑞林"}, "test")
    ledger.add_fact(PATIENT, "x_injection", "曲普瑞林", "2026-08-27", "seed")
    assert client.get("/app/v1/snapshot").status_code == 401
    status = client.get("/app/v1/snapshot", headers=DEVICE).json()
    assert status["as_of"] == clock.iso(now) and status["today"] == "2026-11-18"
    assert status["pads"]["value"] == 2 and status["pads"]["date"] == "2026-11-17"
    assert status["next_injection"]["drug"] == "曲普瑞林"
    assert status["psa"]["unit"] == "ng/mL" and status["testosterone"]["date"] == "2026-11-13"
    assert status["bookings"][0]["date"] == "2026-11-19"
    assert status["trial_checks"][0]["date"] == "2026-11-16"
    assert status["memory"]["address_as"] == "何叔"
    assert status["memory"]["habits"][0]["date"] == "2026-11-15"
    assert all(row["date"] in status["text"] for row in status["readings"])
    assert call(client, "reminder_set", {"at": "2026-11-19T06:00:00+08:00",
                                       "text": "验血", "request_id": "s89-reminder"})["ok"]
    snapshot = call(client, "patient_snapshot")
    assert snapshot["data"]["pads"] == status["pads"]
    result = call(client, "health_overview")
    data = result["data"]
    assert data["snapshot"]["pads"] == status["pads"]
    assert [point["value"] for point in data["trends"]["pads"][:2]] == [2, 3]
    assert [point["value"] for point in data["trends"]["scales"]["ICIQ"][:2]] == [4, 6]
    assert data["trends"]["symptoms"][0]["source"] == "checkin"
    assert data["due"]["bookings"] and data["due"]["next_injection"]
    assert data["due"]["reminders"][0]["source"] == "reminder"
    catalogue = rpc(client, "tools/list").json()["result"]["tools"]
    assert all(next(t for t in catalogue if t["name"] == name)["annotations"]["readOnlyHint"]
               for name in ("doc_recognize", "patient_snapshot", "health_overview"))

    empty = overview.patient_snapshot("P000999")
    assert not {"pads", "psa", "testosterone", "next_injection"}.intersection(empty)
    for field in ("bookings", "trial_checks", "memory"):
        assert empty[field] is None
    assert empty["scales_due"] is None


def test_lab_expiry_and_multi_day_confirmation_skips_only_existing_items(client, monkeypatch):
    text = "采样日期 2026-11-16\n总PSA 0.033 ng/mL\n采样日期 2026-11-17\n总PSA 0.040 ng/mL"
    items = [item("总PSA", "0.033", "ng/mL") | {"date": "2026-11-16"}, item("总PSA", "0.040", "ng/mL")]
    requests = install_upstreams(monkeypatch, text=text, items=items)
    monkeypatch.setattr(uploads, "DECISION_TTL", -1)
    expired = upload(client, content=text.encode())
    assert decide(client, expired).json()["error"]["code"] == "confirm_expired"
    monkeypatch.setattr(uploads, "DECISION_TTL", 600)
    proposal = upload(client, content=text.encode())
    assert proposal["proposal_id"] != expired["proposal_id"] and proposal["status"] == "pending"
    assert decide(client, expired).json()["error"]["code"] == "confirm_expired"
    assert len(requests) == 4
    ledger.add_fact(PATIENT, "x_tpsa", 0.11, DATE, "lab")
    reply = decide(client, proposal).json()
    assert reply["status"] == "partial"
    assert reply["receipt"]["written_items"] == 1 and reply["receipt"]["derived_facts"] == 0
    assert "记下了 1 项" in reply["say"] and "1 项之前记过" in reply["say"]
    assert [item["recorded"] for item in reply["items"]] == [True, False]
    assert reply["items"][1]["reason"] == "already_recorded"
    persisted = [row for row in ledger.facts(PATIENT, "x_tpsa") if row["source_ref"] == proposal["doc_id"]]
    assert len(persisted) == 1 and persisted[0]["observed_at"].startswith("2026-11-16")
    shown = client.get("/app/v1/cards/" + proposal["card_id"], headers=DEVICE).json()["data"]
    assert shown["receipt"] == reply["receipt"] and shown["items"] == reply["items"]
    assert shown["writable_count"] == 1
    assert decide(client, proposal).json()["receipt"] == reply["receipt"]


def test_labs_with_a_borrowed_value_or_incompatible_unit_are_display_only(client, monkeypatch):
    text = f"采样日期 {DATE}\nfPSA 0.040 ng/mL\n睾酮 0.3 ng/mL\n总PSA 0.05 ng/mL"
    install_upstreams(monkeypatch, text=text, items=[item("总PSA", "0.040", "ng/mL"),
                                                    item("睾酮", "0.3", "nmol/L")])
    proposal = upload(client, content=text.encode())
    assert all(entry["reason"] == "source_row_mismatch" for entry in proposal["items"])
    assert proposal["writable_count"] == 0
    response = decide(client, proposal)
    assert response.status_code == 400 and response.json()["error"]["code"] == "invalid_argument"


def test_docx_is_forwarded_unchanged_and_jpeg_is_wrapped(client, monkeypatch):
    from io import BytesIO
    from zipfile import ZipFile

    def jpeg_segment(marker, data):
        return bytes((255, marker)) + struct.pack(">H", len(data) + 2) + data

    exif = b"Exif\0\0MM" + struct.pack(">HIHHHIH", 42, 8, 1, 0x112, 3, 1, 6) + b"\0" * 6
    jpeg = (b"\xff\xd8" + jpeg_segment(0xE1, exif) + jpeg_segment(0xDB, b"\0" + b"\1" * 64)
            + jpeg_segment(0xC0, struct.pack(">BHHBBBB", 8, 1, 1, 1, 1, 0x11, 0))
            + jpeg_segment(0xC4, b"\0\1" + b"\0" * 16 + b"\x10\1" + b"\0" * 16)
            + jpeg_segment(0xDA, bytes((1, 1, 0, 0, 63, 0))) + b"\x3f\xff\xd9")
    document = BytesIO()
    with ZipFile(document, "w") as archive:
        archive.writestr("word/document.xml", "<document/>")
    requests = install_upstreams(monkeypatch)
    upload(client, "report.docx", document.getvalue(), "application/octet-stream")
    assert document.getvalue() in requests[0].content
    upload(client, "report.jpg", jpeg, "image/jpeg")
    assert b"/DCTDecode" in requests[2].content and jpeg in requests[2].content
    assert b"0.0000 -612.0000 612.0000 0.0000 0.0000 612.0000 cm" in requests[2].content


def test_snapshot_uses_phone_time_and_ignores_future_ledger_observations(client, monkeypatch):
    when = datetime.fromisoformat("2026-11-20T10:00:00+08:00")
    monkeypatch.setattr(overview, "phone_now", lambda: when)
    assert clock.today().isoformat() == "2026-11-18"
    db.connect().execute(
        "INSERT INTO facts(patient,point,value_json,observed_at,recorded_at,source_kind) VALUES(?,?,?,?,?,?)",
        (PATIENT, "x_pads", "9", "2026-11-20T12:00:00+08:00", clock.iso(when), "sim"),
    )
    snapshot = client.get("/app/v1/snapshot", headers=DEVICE).json()
    assert snapshot["today"] == "2026-11-20" and snapshot["pads"]["value"] != 9
    result = call(client, "health_overview")
    assert result["as_of"] == result["server_time"] == clock.iso(when)
