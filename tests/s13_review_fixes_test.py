"""Regression coverage for the R3 server review decisions."""
import re
import struct
import zlib
from io import BytesIO
from urllib.parse import urlsplit
from zipfile import ZipFile

import pytest

from superline import clock, db, ledger
from superline.appapi import confirmations, dispatch_due, document_pdf, uploads
from tests.s1_support import DEVICE, OPERATOR, PATIENT, call, client, propose, s1_home
from tests.s89_support import DATE, decide, install_upstreams, item, upload


def test_labs_bind_sampling_group_and_whole_unit(client, monkeypatch):
    text = ("采样日期 2026-11-16\n报告日期 2026-11-18\n总PSA 0.030 ng/mL 0–4\n"
            "采样日期 2026-11-17\n总PSA 0.040 ng/mL/min 0–2\n空腹血糖 6.30 mmol/L 3.9–6.1")
    suggestions = [item("总PSA", "0.030", "ng/mL", date="2026-11-18", ref_range="0–4"),
                   item("总PSA", "0.040", "ng/mL", ref_range="0–2"),
                   item("空腹血糖", "6.30", "mmol/L", ref_range="0–4")]
    install_upstreams(monkeypatch, text=text, items=suggestions)
    result = upload(client, content=text.encode())
    assert result["writable_count"] == 1
    first, second, third = result["items"]
    assert first["writable"] and first["date"] == "2026-11-16" and first["ref_range"] == "0–4"
    assert not second["writable"] and second["reason"] == "source_row_mismatch"
    assert not third["writable"] and third["reason"] == "source_row_mismatch"
    assert decide(client, result).json()["receipt"]["written_items"] == 1


def test_lab_card_count_and_receipt_distinguish_derived_facts(client, monkeypatch):
    install_upstreams(monkeypatch)
    result = upload(client)
    card = client.get("/app/v1/cards/" + result["card_id"], headers=DEVICE).json()["data"]
    assert card["writable_count"] == sum(item["writable"] for item in card["items"]) == 3
    assert all("reason" in item for item in card["items"])
    receipt = decide(client, result).json()["receipt"]
    assert (receipt["written_items"], receipt["derived_facts"]) == (3, 1)
    assert len(receipt["fact_ids"]) == 4
    assert upload(client)["receipt"] == receipt


def test_lab_source_is_dated_on_patient_surfaces(client, monkeypatch):
    first = call(client, "ledger_add", {"point": "x_tpsa", "value": 0.02, "observed_at": DATE,
                                       "request_id": "s13-self-add"})
    assert first["data"]["fact"]["source_kind"] == "patient_report"
    assert "你自己说的" in first["say"] and "11 月 17 日" in first["say"]
    corrected = call(client, "ledger_correct", {"fact_id": first["data"]["fact"]["id"], "value": 0.025,
                                               "request_id": "s13-self-edit"})
    assert corrected["data"]["fact"]["source_label"] == "你说的"
    snapshot = client.get("/app/v1/snapshot", headers=DEVICE).json()
    assert snapshot["psa"]["source_label"] == "你说的" and "你说的" in snapshot["text"]
    install_upstreams(monkeypatch)
    result = upload(client)
    assert decide(client, result).json()["receipt"]["written_items"] == 3
    over = call(client, "health_overview")["data"]
    assert [(row["source_label"], row["date"]) for row in over["trends"]["psa"][:2]] == [
        ("化验单", DATE), ("你说的", DATE)]
    url = client.get("/app/v1/page-link", headers=DEVICE, params={"page": "trajectory"}).json()["url"]
    client.get("/m/trajectory?" + urlsplit(url).query)
    tasks = client.get("/m/api/trajectory?include_peers=0").json()["tasks"]
    # Round 5: the trajectory rows no longer repeat the source label; the date and value stay.
    assert all(any(label in row["detail"] and row["date"] == DATE for row in tasks)
               for label in ("PSA 0.04", "PSA 0.025"))


def test_operator_confirmation_is_opt_in_and_never_discloses_token(client, monkeypatch):
    monkeypatch.delenv("SUPERLINE_OPERATOR_CONFIRM", raising=False)
    ref = propose(client)
    body = {"patient": PATIENT, "kind": "proposal", "ref": ref}
    assert "签发确认凭证" not in client.get("/admin/", headers=OPERATOR).text
    assert client.post("/admin/confirm", headers=OPERATOR, json=body).status_code == 403
    assert not db.connect().execute("SELECT 1 FROM confirm_tokens").fetchone()
    monkeypatch.setenv("SUPERLINE_OPERATOR_CONFIRM", "1")
    response = client.post("/admin/confirm", headers=OPERATOR, json=body)
    assert response.status_code == 200 and response.json()["status"] == "issued"
    form = client.post("/admin/confirm", headers=OPERATOR, data=body)
    assert form.status_code == 200 and "已签发" in form.text
    assert "cfm_" not in form.text and "confirm_token" not in response.json()
    with db.tx() as conn:
        token = confirmations.mint(conn, PATIENT, "proposal", ref)
    assert call(client, "booking_submit", {"proposal_id": ref, "confirm_token": token,
                                           "request_id": "s13-op-submit"})["ok"]


def test_upload_filename_and_tool_audit_redact_embedded_credentials(client, monkeypatch):
    requests = install_upstreams(monkeypatch)
    token = "cfm_" + "A" * 31 + "-"
    result = upload(client, f"clinic/path/prefix-{token}.txt")
    card = client.get("/app/v1/cards/" + result["card_id"], headers=DEVICE).json()
    assert "clinic/path" not in card["data"]["source"]["file_name"]
    assert token not in card["data"]["source"]["file_name"]
    assert re.search(rb'filename="report-[0-9a-f]{32}\.txt"', requests[0].content)
    assert token.encode() not in requests[0].content
    req = f"pre-{token}-post"
    response = call(client, "ledger_add", {"point": "x_tpsa", "value": 0.03, "request_id": req})
    assert not response["ok"]
    assert db.connect().execute("SELECT request_id FROM tool_calls ORDER BY id DESC LIMIT 1").fetchone()[0] is None
    assert not db.connect().execute("SELECT 1 FROM facts WHERE request_id=?", (req,)).fetchone()


@pytest.mark.parametrize("color,depth,palette,transparency", [
    (3, 1, b"\0" * 6, b"\xff" * 3),
    (6, 8, None, b"\0"),
    (0, 8, None, b"\0"),
    (3, 2, b"\0" * 9, b"\0\xff\0"),
])
def test_png_rejects_bad_transparency_before_inflating(monkeypatch, color, depth, palette, transparency):
    def chunk(kind, value):
        return struct.pack(">I", len(value)) + kind + value + struct.pack(">I", zlib.crc32(kind + value))

    raw = document_pdf.PNG + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, depth, color, 0, 0, 0))
    if palette:
        raw += chunk(b"PLTE", palette)
    raw += chunk(b"tRNS", transparency) + chunk(b"IDAT", b"") + chunk(b"IEND", b"")

    def unexpected():
        pytest.fail("metadata must be checked before inflating samples")

    monkeypatch.setattr(document_pdf.zlib, "decompressobj", unexpected)
    with pytest.raises(ValueError):
        document_pdf.single_page(raw, "image/png")


@pytest.mark.parametrize("limit,value", [("MAX_DOCX_ENTRIES", 1), ("MAX_DOCX_ENTRY", 4), ("MAX_DOCX_TOTAL", 9)])
def test_docx_budgets_reject_before_ocr(client, monkeypatch, limit, value):
    calls = install_upstreams(monkeypatch)
    monkeypatch.setattr(uploads, limit, value)
    doc = BytesIO()
    with ZipFile(doc, "w") as archive:
        archive.writestr("word/document.xml", "1234")
        archive.writestr("word/extra.xml", "123456")
    request = client.build_request("POST", "/app/v1/uploads", headers=DEVICE,
                                   files={"file": ("report.docx", doc.getvalue(), uploads.DOCX)})
    body = request.read()
    assert client.send(request).status_code == 400
    headers = {"Content-Type": request.headers["content-type"], **DEVICE}
    streamed = client.build_request("POST", "/app/v1/uploads", headers=headers,
                                    content=iter((body[:80], body[80:])))
    assert "content-length" not in streamed.headers
    assert client.send(streamed).status_code == 400
    assert not calls


def test_bootstrap_advertises_only_upload_formats(client):
    accept = client.get("/app/v1/bootstrap", headers=DEVICE).json()["documents"]["accept"]
    assert set(accept) == {"image/jpeg", "image/png", uploads.DOCX, "application/pdf", "text/plain"}
    unsupported = client.post("/app/v1/uploads", headers=DEVICE,
                              files={"file": ("report.webp", b"RIFF", "image/webp")})
    assert unsupported.status_code == 400


def test_patient_history_uses_wall_cutoff_and_injection_stays_pending(client, wall_clock):
    now = clock.real.iso()
    conn = db.connect()
    conn.execute("""INSERT INTO facts(patient,point,value_json,observed_at,recorded_at,source_kind)
                    VALUES (?,?,?,?,?,'sim')""", (PATIENT, "x_pads", "9", "2026-11-18T09:00:00+08:00", now))
    for ref, service, day in (("s13-inj", "inject", "2026-11-18"), ("s13-lab", "lab", "2026-11-19")):
        conn.execute("INSERT INTO bookings(id,patient,service,date,time,status,created_at) VALUES(?,?,?,?,?,'booked',?)",
                     (ref, PATIENT, service, day, "07:30", now))
    url = client.get("/app/v1/page-link", headers=DEVICE, params={"page": "trajectory"}).json()["url"]
    client.get("/m/trajectory?" + urlsplit(url).query)
    timeline = call(client, "ledger_timeline", {"limit": 4})["data"]["items"]
    assert any(row["kind"] == "booking" and row["data"]["id"] == "s13-lab" for row in timeline)
    assert not any(row["kind"] == "fact" and row["data"]["value"] == 9 for row in timeline)
    assert client.get("/app/v1/snapshot", headers=DEVICE).json()["pads"]["value"] != 9
    for rows in (client.get("/m/api/trajectory?include_peers=0").json()["history"],
                 client.get("/m/api/ledger?point=x_pads&until=2026-11-18").json()["facts"],
                 call(client, "ledger_query", {"point": "x_pads"})["data"]["facts"]):
        assert all(row["value"] != 9 for row in rows)
    client.portal.call(dispatch_due)
    assert not conn.execute("SELECT 1 FROM facts WHERE source_ref='s13-inj'").fetchone()
    trajectory = client.get("/m/api/trajectory?include_peers=0").json()["tasks"]
    injection = next(row for row in trajectory if row["id"] == "booking:s13-inj")
    assert injection["status"] == "pending_confirmation" and not injection["done"]
    wall_clock.set("2026-11-20T08:00:00+08:00")
    client.portal.call(dispatch_due)
    facts = call(client, "ledger_query", {"point": "x_tpsa"})["data"]["facts"]
    simulated = next(row for row in facts if row["source_ref"] == "s13-lab")
    assert simulated["source_kind"] == "sim_hospital" and simulated["source_label"] == "临江医院"


def test_trial_review_versions_require_new_consent_and_preserve_history(client):
    from superline.integrations import trials_v2
    from superline.tools import trials

    tid = "NCT04972669"
    args = {"trial_id": tid}
    service = trials.adapter().service

    def start(request_id):
        with db.tx() as conn:
            token = confirmations.mint(conn, PATIENT, "trial", tid)
        result = call(client, "trial_match_start", {**args, "request_id": request_id, "confirm_token": token})
        client.portal.call(service.wait_idle, 5)
        return result["data"]["job_id"]

    def get_card():
        return next(row for row in trials.trials_view(PATIENT)["trials"] if row["trial_id"] == tid)

    first = start("s13-trial-001")
    original = get_card()["match"]
    assert original["job_id"] == first and original["finished_at"] and original["facts_version"]
    assert original["criteria_version"]
    ledger.add_fact(PATIENT, "x_tpsa", 0.08, DATE, "patient_report")
    stale = get_card()
    assert stale["match"] is None and stale["match_history"][0]["job_id"] == first
    history = call(client, "trial_match_result", args)["data"]["runs"][0]
    assert history["historical"] and history["finished_at"] == original["finished_at"]
    assert call(client, "trial_match_start", {**args, "request_id": "s13-trial-ask"})["data"]["status"] == "awaiting_confirmation"
    second = start("s13-trial-002")
    assert second != first and get_card()["match"]["job_id"] == second
    store = trials_v2.catalogue()
    store.upsert([{"trial_id": tid, "eligibility": {"inclusion": ["新的入选条件"]},
                   "last_update": "2026-11-18", "sources": ["ctgov_api_v2"]}])
    after = get_card()
    assert after["match"] is None
    assert {row["job_id"] for row in after["match_history"]} == {first, second}
    assert call(client, "trial_match_start", {**args, "request_id": "s13-trial-criteria"})["data"]["status"] == "awaiting_confirmation"


def test_trial_merge_keeps_missing_fields_and_honors_explicit_removals(tmp_db):
    from superline.integrations.trials_v2 import Store, sources

    store = Store(tmp_db)
    tid = "ChiCTR2100042500"
    store.upsert([{"trial_id": tid, "title_zh": "原题", "contacts": [{"name": "研究中心"}],
                   "sites": [{"name": "临江医院"}], "eligibility": {"inclusion": ["年龄要求"], "exclusion": []},
                   "design": {"randomized": True}, "sources": ["registry_detail"]}])
    summary = sources.evimed_record({"registrationNo": tid, "title": "新题", "studyType": "INTERVENTIONAL"}, 0)
    store.upsert([summary])
    row = store.get(tid)
    assert row["title_zh"] == "新题" and row["contacts"] and row["sites"] and row["eligibility"]
    assert row["design"]["randomized"] is True
    store.upsert([{"trial_id": tid, "contacts": None, "removed_fields": ["contacts"],
                   "sources": ["registry_detail"]}])
    assert store.get(tid)["contacts"] is None and store.get(tid)["sites"]


async def test_trial_refresh_retries_upstream_failure_same_day(tmp_db):
    from collections import Counter
    from superline.integrations.trials_v2 import Store, refresh

    store = Store(tmp_db)
    store.upsert([{"trial_id": "ChiCTR2100042500", "title_zh": "现有试验"}])

    class Registry:
        fails = True

        async def ct_updates(self, since, known):
            return {}, Counter({"ctgov:query": 1}) if self.fails else Counter()

        async def evimed_updates(self, known):
            return {}, Counter()

        async def ct_details(self, ids):
            return [], Counter()

    upstream = Registry()
    slot = "2026-11-18"
    first = await refresh.run(store, registry=upstream, slot=slot)
    assert first["sources"]["ctgov"]["status"] == "failed"
    assert first["sources"]["evimed"]["status"] == "succeeded"
    assert store.last_daily_slot() is None and len(store.rows()) == 1
    upstream.fails = False
    second = await refresh.run(store, registry=upstream, slot=slot)
    assert second["sources"]["ctgov"]["status"] == "succeeded"
    assert store.last_daily_slot() == slot and len(store.rows()) == 1


def test_image_conversion_limits_simultaneous_work(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    converting = Barrier(3)
    release = Event()

    def wrap(content, mime):
        converting.wait(timeout=5)
        assert release.wait(timeout=5)
        return b"pdf"

    monkeypatch.setattr(document_pdf, "_single_page", wrap)
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(document_pdf.single_page, document_pdf.PNG, "image/png") for _ in range(2)]
        try:
            converting.wait(timeout=5)
            with pytest.raises(document_pdf.ConversionBusy):
                document_pdf.single_page(document_pdf.PNG, "image/png")
        finally:
            release.set()
        assert [future.result() for future in futures] == [b"pdf", b"pdf"]


def test_mapped_lab_correction_and_forecast_keep_patient_source(client):
    result = call(client, "ledger_add", {"point": "x_leak_g", "value": 12, "observed_at": DATE,
                                        "request_id": "s13-leak-add"})
    assert result["data"]["fact"]["source_kind"] == "patient_report"
    for point in ("point_637", "point_638"):
        assert ledger.latest(PATIENT, point)["source_kind"] == "patient_report"
    corrected = call(client, "ledger_correct", {"fact_id": result["data"]["fact"]["id"], "value": 15,
                                               "request_id": "s13-leak-correct"})
    assert corrected["data"]["fact"]["source_kind"] == "patient_report"
    assert ledger.latest(PATIENT, "point_637")["value"] == 15
    forecast = call(client, "forecast", {"weeks": 4})
    source = forecast["data"]["start"]["lab_input"]
    assert source["source_label"] == "你说的" and source["observed_at"] == DATE
    assert "情景" in forecast["say"]


def test_identical_lab_rows_from_two_samples_are_display_only(client, monkeypatch):
    text = "采样日期 2026-11-16\n总PSA 0.040 ng/mL\n采样日期 2026-11-17\n总PSA 0.040 ng/mL"
    install_upstreams(monkeypatch, text=text, items=[item("总PSA", "0.040", "ng/mL")])
    result = upload(client, content=text.encode())
    assert result["writable_count"] == 0
    assert result["items"][0]["date"] is None
    assert result["items"][0]["source_lines"] == ["总PSA 0.040 ng/mL"]
    assert decide(client, result).status_code == 400



def test_legacy_mapped_report_corrections_keep_patient_source(client):
    original = ledger.add_fact(PATIENT, "x_glucose", 6.3, DATE, "lab", source_ref="doc_legacy")
    corrected = call(client, "ledger_correct", {"fact_id": original["id"], "value": 6.4,
                                               "request_id": "s13-legacy-correction"})
    assert corrected["ok"]
    conn = db.connect()
    conn.execute("UPDATE facts SET source_kind='correction' WHERE source_ref=? AND supersedes IS NOT NULL",
                 ("doc_legacy",))
    # A start skips a repair this database has had; these rows stand for a database from before it.
    assert conn.execute("SELECT 1 FROM repairs_done WHERE name='ledger-legacy-sources-2026-11'").fetchone()
    ledger.init()
    assert ledger.latest(PATIENT, "x_glucose")["source_kind"] == "correction"
    conn.execute("DELETE FROM repairs_done WHERE name='ledger-legacy-sources-2026-11'")
    ledger.init()
    assert ledger.latest(PATIENT, "x_glucose")["source_kind"] == "patient_report"
    assert ledger.latest(PATIENT, "point_409")["source_label"] == "你说的"
    assert conn.execute("SELECT 1 FROM repairs_done WHERE name='ledger-legacy-sources-2026-11'").fetchone()


def test_future_sample_is_display_only(client, monkeypatch):
    text = "采样日期 2026-11-19\n总PSA 0.040 ng/mL"
    install_upstreams(monkeypatch, text=text, items=[item("总PSA", "0.040", "ng/mL")])
    result = upload(client, content=text.encode())
    assert result["writable_count"] == 0
    assert result["items"][0]["reason"] == "future_date"
    assert decide(client, result).status_code == 400
