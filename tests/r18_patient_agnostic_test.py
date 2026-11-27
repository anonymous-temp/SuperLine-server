"""R18: no patient is built into the server. Any patient id works (one outside the cohort with no data at all, one
seeded from a seed file), patients never see each other's data, a patient is purged from the schema alone, and tool
results reach the model whole."""
import json
import sqlite3
import subprocess
import sys
from datetime import timedelta

from superline import clock, db, ledger, profile, seeds
from superline.config import ROOT
from tests.s1_support import OPERATOR, call, client, rpc, s1_home  # noqa: F401
from tests.s89_support import upload

A, B, NEW = "P400002", "P400003", "P400001"
TOKENS = {"dev-a": A, "dev-b": B, "dev-new": NEW}
DEV_A, DEV_B, DEV_NEW = ({"Authorization": f"Bearer {token}"} for token in TOKENS)
MARK = "隔离标记甲"


def _devices(s1_home):
    (s1_home / "test-credentials" / "devices.json").write_text(json.dumps(TOKENS))


def _read_tools():
    return [("ledger_query", {}), ("ledger_timeline", {}), ("patient_snapshot", {}), ("health_overview", {}),
            ("today", {}), ("mem_open", {}), ("mem_list", {}), ("mem_recall", {"query": MARK}),
            ("news_for_me", {}), ("trial_match_result", {}), ("scale_due", {}),
            ("trial_prescreen", {})]


def test_a_patient_with_no_data_outside_the_cohort_uses_every_read_path(client, s1_home):
    _devices(s1_home)
    boot = client.get("/app/v1/bootstrap", headers=DEV_NEW)
    assert boot.status_code == 200, boot.text
    body = boot.json()
    assert body["patient"] == {"id": NEW, "alias": NEW}
    assert body["assistant"]["greeting"].startswith("你好")
    assert "周叔" not in json.dumps(body, ensure_ascii=False) and "林叔" not in json.dumps(body, ensure_ascii=False)
    snap = client.get("/app/v1/snapshot", headers=DEV_NEW).json()
    assert snap["readings"] is None and snap["next_injection"] is None and snap["scales_due"] is None
    for name, args in _read_tools():
        result = call(client, name, args, headers=DEV_NEW)
        assert result["ok"] or result["error"]["code"] in ("not_found",), (name, result)
    assert client.get("/app/v1/inbox?wait=0", headers=DEV_NEW).status_code == 200
    today = call(client, "today", headers=DEV_NEW)
    assert today["data"]["bookings"] == []
    state = client.post("/wm/v1/state", headers=OPERATOR, json={"patient": NEW})
    assert state.status_code == 200
    body = state.json()
    assert body["patient"] == NEW and body["disease"] is None
    assert body["insufficient"] is True and body["drivers"] == []
    baseline = client.post("/wm/v1/baseline", headers=OPERATOR, json={"patient": NEW, "point": "x_cea"})
    assert baseline.status_code == 200 and baseline.json()["n"] == 0


def test_operator_reseeds_any_patient_from_a_seed_file(client, s1_home):
    _devices(s1_home)
    assert client.post(f"/admin/patients/{A}/reseed", json={"seed": "lung-demo"}).status_code == 401
    bad = client.post(f"/admin/patients/{A}/reseed", headers=OPERATOR, json={"seed": "no-such-seed"})
    assert bad.status_code == 400 and "lung-demo" in bad.json()["error"]["allowed"]
    seeded = client.post(f"/admin/patients/{A}/reseed", headers=OPERATOR, json={"seed": "lung-demo"})
    assert seeded.status_code == 200, seeded.text
    assert seeded.json()["seeded"]["facts"] == 19 and "address_as" in seeded.json()["seeded"]["profile"]
    boot = client.get("/app/v1/bootstrap", headers=DEV_A).json()
    assert boot["patient"]["alias"] == "林叔" and "林叔" in boot["assistant"]["persona_prompt"]
    assert boot["assistant"]["greeting"].startswith("林叔，")
    assert [a["label"] for a in boot["medical_layer"]["quick_actions"]][1] == "调病历"
    snap = client.get("/app/v1/snapshot", headers=DEV_A).json()
    points = [item["point"] for item in snap["readings"]]
    assert "x_cea" in points and "x_tpsa" not in points and snap["scales_due"] is None
    card = client.get(f"/api/v1/patients/{A}", headers=OPERATOR).json()
    assert card["disease"]["outcome"]["unit"] == "ng/mL" and card["disease"]["horizon"]["default"] == 52
    assert card["forecast_metrics"]["outcome"] == 4.6
    assert card["forecast_metrics"]["weeks"] is not None
    assert "threshold" not in card["disease"]["goal"]
    dates = [item["date"] for item in snap["readings"]]
    assert dates == sorted(dates, reverse=True)
    newest = clock.real.today() - timedelta(days=30)
    cea = next(item for item in snap["readings"] if item["point"] == "x_cea")
    assert cea["value"] == 4.6 and cea["date"] == newest.isoformat()
    note = ledger.latest(A, "x_note")["value"]
    assert "{days_ago" not in note and (clock.real.today() - timedelta(days=220)).isoformat() in note
    # The same seed again resets first: nothing doubles.
    again = client.post(f"/admin/patients/{A}/reseed", headers=OPERATOR, json={"seed": "lung-demo"}).json()
    assert again["removed"]["facts"] == 19 and len(ledger.facts(A)) == 19
    # A reset without a seed leaves nothing of his behind.
    cleared = client.post(f"/admin/patients/{A}/reseed", headers=OPERATOR, json={"seed": None}).json()
    assert cleared["seeded"]["facts"] == 0 and ledger.facts(A) == [] and profile.get(A) == {}
    assert client.get("/app/v1/bootstrap", headers=DEV_A).json()["patient"]["alias"] == A


def test_two_patients_never_see_each_other(client, s1_home, monkeypatch):
    from tests.s89_support import install_upstreams

    _devices(s1_home)
    install_upstreams(monkeypatch)
    for patient in (A, B):
        profile.put(patient, "simulated_hospital", True, "test")
    writes = [
        ("ledger_add", {"point": "x_note", "value": f"{MARK} 备注", "request_id": "iso-ledger-0001"}),
        ("ledger_add", {"point": "x_cea", "value": 12.5, "request_id": "iso-ledger-0002"}),
        ("reminder_set", {"in_minutes": 30, "text": f"{MARK} 吃药", "request_id": "iso-remind-0001"}),
        ("mem_remember", {"text": f"{MARK} 喜欢早上散步", "category": "habit", "address_as": "甲叔",
                          "request_id": "iso-memory-0001"}),
        ("booking_propose", {"request_id": "iso-book-0001",
                             "items": [{"service": "lab", "date": (clock.real.today() + timedelta(days=1)).isoformat(),
                                        "time": "07:30"}]}),
    ]
    results = {}
    for name, args in writes:
        results[name] = call(client, name, args, headers=DEV_A)
        assert results[name]["ok"], (name, results[name])
    doc = upload(client, headers=DEV_A)
    a_view = json.dumps([call(client, name, args, headers=DEV_A) for name, args in _read_tools()], ensure_ascii=False)
    assert MARK in a_view and "甲叔" in a_view
    for name, args in _read_tools():
        seen = json.dumps(call(client, name, args, headers=DEV_B), ensure_ascii=False)
        assert MARK not in seen and "甲叔" not in seen and "12.5" not in seen, name
    seen = json.dumps([client.get(path, headers=DEV_B).json() for path in
                       ("/app/v1/bootstrap", "/app/v1/snapshot", "/app/v1/inbox?wait=0")], ensure_ascii=False)
    assert MARK not in seen and "甲叔" not in seen
    assert client.get("/app/v1/cards/" + doc["card_id"], headers=DEV_B).status_code == 404
    proposal = results["booking_propose"]["data"]["proposal_id"]
    assert client.get(f"/app/v1/proposals/{proposal}", headers=DEV_A).status_code == 200
    assert client.get(f"/app/v1/proposals/{proposal}", headers=DEV_B).status_code == 404
    rows = db.connect().execute("SELECT count(*) FROM facts WHERE patient=?", (B,)).fetchone()[0]
    assert rows == 0


def test_hospital_login_rejects_credentials_shared_by_two_patients(client, s1_home):
    _devices(s1_home)
    credentials = {"card": "9307 1174", "name": "何宁"}
    for patient in (A, B):
        profile.put(patient, "simulated_hospital", True, "test")
    profile.put(A, "hospital_login", credentials, "test")
    assert profile.hospital_patient(credentials["card"], credentials["name"]) == A
    profile.put(B, "hospital_login", credentials, "test")
    assert profile.hospital_patient(credentials["card"], credentials["name"]) is None


def test_purge_script_removes_one_patient_from_the_schema_alone(client, s1_home):
    _devices(s1_home)
    for patient in (A, B):
        with db.tx() as conn:
            seeds.apply(conn, patient, seeds.load("lung-demo"))
            conn.execute("INSERT INTO trial_runs VALUES (?,?,?,?,?,?,?)",
                         (f"job-{patient}", patient, "NCT00000001", "done", "{}", clock.real.iso(), clock.real.iso()))
            conn.execute("INSERT INTO trial_run_inputs VALUES (?,?,?,?)", (f"job-{patient}", "f", "c", "{}"))
    # A table added later with a patient column is found too.
    db.connect().execute("CREATE TABLE later_feature (patient TEXT, note TEXT)")
    db.connect().executemany("INSERT INTO later_feature VALUES (?, 'x')", [(A,), (B,)])
    path = str(db.connect().execute("PRAGMA database_list").fetchone()["file"])
    script = [sys.executable, str(ROOT / "scripts/purge_patient.py"), A, "--db", path]
    dry = subprocess.run([*script, "--dry-run"], capture_output=True, text=True, check=True)
    assert "would delete" in dry.stdout and len(ledger.facts(A)) == 19
    done = subprocess.run(script, capture_output=True, text=True, check=True)
    counts = dict(line.split() for line in done.stdout.splitlines() if len(line.split()) == 2)
    assert counts["facts"] == "19" and counts["later_feature"] == "1" and counts["trial_run_inputs"] == "1"
    conn = sqlite3.connect(path)
    for table in ("facts", "patient_profile", "trial_runs", "later_feature"):
        assert conn.execute(f"SELECT count(*) FROM {table} WHERE patient=?", (A,)).fetchone()[0] == 0, table
        assert conn.execute(f"SELECT count(*) FROM {table} WHERE patient=?", (B,)).fetchone()[0] > 0, table
    assert conn.execute("SELECT count(*) FROM trial_run_inputs").fetchone()[0] == 1


def test_rollout_keeps_every_option_summary(client, s1_home):
    day = clock.real.today() + timedelta(days=1)
    while day.weekday() == 6:
        day += timedelta(days=1)
    result = call(client, "sched_rollout", {"date": day.isoformat(), "services": ["lab", "inject", "clinic"], "dept": "泌尿外科"})
    data = result["data"]
    assert "truncated" not in data and data["routes"]
    for route in data["routes"]:
        assert {"name", "steps", "minutes_median", "minutes_p90", "trips", "recommended"} <= route.keys()
        assert route["minutes_p90"] >= route["minutes_median"]


def test_tool_results_are_not_cut_to_a_character_budget(client, s1_home):
    with db.tx() as conn:
        for day in range(60):
            ledger.store_batch(conn, [], "P000043", {"x_note": f"第 {day} 天的备注，" + "长" * 150},
                               (clock.real.today() - timedelta(days=day)).isoformat(), "seed")
    result = rpc(client, "tools/call", {"name": "ledger_query", "arguments": {"point": "x_note"}}).json()["result"]
    body = result["structuredContent"]
    assert len(result["content"][0]["text"]) > 3500 and "truncated" not in body["data"]


def test_existing_private_apk_installations_keep_their_accounts(client):
    from superline import auth, installations

    def handset():
        import secrets
        import uuid

        token = f"sl1.{uuid.uuid4()}.{secrets.token_hex(32)}"
        return token, {"Authorization": f"Bearer {token}"}

    with db.tx() as conn:
        patients = []
        for owner in ("P800001", "P800002"):
            token, headers = handset()
            conn.execute("INSERT INTO installations(digest,owner) VALUES (?,?)", (installations.digest(token), owner))
            patients.append((headers, owner))
    for device, owner in patients:
        assert client.get("/app/v1/bootstrap", headers=device).json()["patient"]["id"] == owner
        url = client.get("/app/v1/page-link?page=memory", headers=device).json()["url"]
        assert auth.check_page_token(url.split("?t=")[1]) == owner
        assert client.get("/app/v1/account/recovery-code", headers=device).status_code == 200
    assert client.get("/app/v1/bootstrap", headers=handset()[1]).status_code == 401


def test_two_equal_lab_measurements_keep_both_analytes(client):
    from superline.tools.overview import patient_snapshot
    with db.tx() as conn:
        ledger.store_batch(conn, [], A, {"x_cea": 4.0, "x_glucose": 4.0}, clock.real.today().isoformat(),
                           "lab", source_ref="shared-lab-report")
    keys = {r["point"] for r in patient_snapshot(A)["readings"]}
    assert {"x_cea", "x_glucose"} <= keys
    assert "point_409" not in keys


async def test_old_news_summary_requires_source_review(monkeypatch):
    from superline.integrations import frontier
    item = {"title": "Study title", "summary": "A feasibility study measured enrolment."}
    old = {"sentences": ["旧摘要之一。", "旧摘要之二。", "旧摘要之三。"]}
    assert frontier._rewrite_variant(old, False, item) is None

    async def reject(messages, max_tokens):
        return '{"accepted":false,"reason":"personal treatment advice"}'
    monkeypatch.setattr(frontier, "llm_chat", reject)
    assert not await frontier._review_summary(item, ["治疗建议"], False)
