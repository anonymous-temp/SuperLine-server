import gzip
import os
import shutil
import re
import secrets
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta
from types import SimpleNamespace

from superline import auth, db, ids, installations, profile, purge
from superline.config import CONFIG, ROOT
from superline.tools import memory
from tests.s1_support import OPERATOR, client, s1_home  # noqa: F401

ENROLL = "/app/v1/enroll"
RECOVER = "/app/v1/recover"
CODE = "/app/v1/account/recovery-code"
DELETE = "/app/v1/account/delete"
BOOTSTRAP = "/app/v1/bootstrap"


def device():
    token = f"sl2.{secrets.token_hex(32)}"
    return {"Authorization": f"Bearer {token}"}


def test_enrollment_allocates_after_population_and_reuses_identity(client):
    first, second = device(), device()
    assert client.get(BOOTSTRAP, headers=first).status_code == 401
    a = client.post(ENROLL, headers=first)
    b = client.post(ENROLL, headers=second)
    assert a.status_code == b.status_code == 201
    assert a.json()["patient_id"] == ids.patient(CONFIG.pop_n + 1)
    assert b.json()["patient_id"] == ids.patient(CONFIG.pop_n + 2)
    again = client.post(ENROLL, headers=first)
    assert again.status_code == 200
    assert again.json()["patient_id"] == a.json()["patient_id"]
    assert "recovery_code" not in again.json()
    raw = a.json()["recovery_code"].replace("-", "")
    assert installations.CODE.fullmatch(raw)
    assert db.connect().execute("SELECT code_hash FROM account_recovery WHERE patient=?",
                                (a.json()["patient_id"],)).fetchone()[0] == installations.digest(raw)


def test_enrollment_skips_existing_records_and_has_no_private_slot_cap(client, monkeypatch):
    monkeypatch.setattr(CONFIG, "enrollment_per_ip_hour", 100)
    first = ids.patient(CONFIG.pop_n + 1)
    with db.tx() as conn:
        profile.put(first, "address_as", "Test record", "test", conn=conn)
    for i in range(2, 68):
        response = client.post(ENROLL, headers=device())
        assert response.status_code == 201
        assert response.json()["patient_id"] == ids.patient(CONFIG.pop_n + i)


def test_enrollment_limits_and_count_reasons(client, monkeypatch):
    monkeypatch.setattr(CONFIG, "enrollment_per_ip_hour", 1)
    monkeypatch.setattr(CONFIG, "enrollment_per_day", 2)
    monkeypatch.setattr(installations, "time", SimpleNamespace(time=lambda: 123 * 86400 + 5))
    a = device()
    assert client.post(ENROLL, headers=a).status_code == 201
    assert client.post(ENROLL, headers=a).status_code == 200
    denied = client.post(ENROLL, headers={**device(), "X-Forwarded-For": "203.0.113.9"})
    assert denied.status_code == 429
    assert denied.json()["reason"] == "enrollment_ip_hour"
    assert denied.headers["Retry-After"] == "3595"
    monkeypatch.setattr(installations, "time", SimpleNamespace(time=lambda: 123 * 86400 + 3600))
    assert client.post(ENROLL, headers=device()).status_code == 201
    monkeypatch.setattr(installations, "time", SimpleNamespace(time=lambda: 123 * 86400 + 7200))
    denied = client.post(ENROLL, headers=device())
    assert denied.status_code == 429
    assert denied.json()["reason"] == "enrollment_day"
    monkeypatch.setattr(CONFIG, "enrollment_enabled", False)
    assert client.post(ENROLL, headers=a).status_code == 200
    denied = client.post(ENROLL, headers=device())
    assert denied.status_code == 503
    assert denied.json()["reason"] == "enrollment_disabled"
    reasons = db.connect().execute("SELECT key,count FROM account_limits WHERE kind='denied'")
    assert dict(reasons) == {"enrollment_ip_hour": 1, "enrollment_day": 1, "enrollment_disabled": 1}


def test_recovery_rotates_code_and_revokes_old_bearer_and_page_links(client):
    old, new = device(), device()
    enrolled = client.post(ENROLL, headers=old).json()
    patient = enrolled["patient_id"]
    page = client.get("/app/v1/page-link?page=memory", headers=old).json()["url"].split("?t=")[1]
    assert auth.check_page_token(page) == patient
    code = client.get(CODE, headers=old)
    assert code.status_code == 200 and code.headers["Cache-Control"] == "no-store"
    assert code.json()["recovery_code"] == enrolled["recovery_code"]
    assert client.get(CODE, headers=old).json()["recovery_code"] == enrolled["recovery_code"]
    current = client.post(CODE, headers=old).json()["recovery_code"]
    assert current != enrolled["recovery_code"]
    assert client.get(CODE, headers=old).json()["recovery_code"] == current
    assert client.post(RECOVER, headers=new, json={"recovery_code": enrolled["recovery_code"]}).status_code == 401
    body = {"recovery_code": current.lower().replace("-", " ")}
    assert client.post(RECOVER, headers=old, json=body).status_code == 409
    recovered = client.post(RECOVER, headers=new, json=body)
    assert recovered.status_code == 200
    assert recovered.json()["patient_id"] == patient
    assert recovered.json()["recovery_code"] != current
    assert client.get(CODE, headers=new).json()["recovery_code"] == recovered.json()["recovery_code"]
    assert client.post(RECOVER, headers=new, json=body).json()["patient_id"] == patient
    assert client.post(RECOVER, headers=device(), json=body).status_code == 401
    assert client.get(BOOTSTRAP, headers=old).status_code == 401
    assert client.post(ENROLL, headers=old).status_code == 401
    assert client.post(DELETE, headers=old, json={"confirm": True}).status_code == 401
    assert auth.check_page_token(page) is None
    assert client.get(BOOTSTRAP, headers=new).json()["patient"]["id"] == patient


def test_recovery_limits_each_ip_and_code_independently(client, monkeypatch):
    monkeypatch.setattr(CONFIG, "recovery_per_ip_hour", 2)
    monkeypatch.setattr(CONFIG, "recovery_per_code_hour", 1)
    wrong = {"recovery_code": "AAAA-AAAA-AAAA-AAAA"}
    assert client.post(RECOVER, headers=device(), json=wrong).status_code == 401
    denied = client.post(RECOVER, headers=device(), json=wrong)
    assert denied.status_code == 429
    assert denied.json()["reason"] == "recovery_code_hour"
    assert denied.headers["Retry-After"]
    denied = client.post(RECOVER, headers=device(), json={"recovery_code": "BBBB-BBBB-BBBB-BBBB"})
    assert denied.status_code == 429
    assert denied.json()["reason"] == "recovery_ip_hour"
    assert installations.recover(device()["Authorization"][7:], "other-source", wrong["recovery_code"])[0]["reason"] == "recovery_code_hour"


def test_deletion_purges_patient_and_retries_platform_failure(client, monkeypatch):
    deleted, kept = device(), device()
    a = client.post(ENROLL, headers=deleted).json()
    b = client.post(ENROLL, headers=kept).json()
    patient, neighbor = a["patient_id"], b["patient_id"]
    with db.tx() as conn:
        for owner in (patient, neighbor):
            profile.put(owner, "address_as", "Test record", "test", conn=conn)
        conn.execute("CREATE TABLE custom_parent(patient TEXT,doc_id TEXT)")
        conn.execute("CREATE TABLE custom_children(doc_id TEXT,note TEXT)")
        for owner in (patient, neighbor):
            conn.execute("INSERT INTO custom_parent VALUES (?,?)", (owner, owner))
            conn.execute("INSERT INTO custom_children VALUES (?,?)", (owner, "private"))
    adapter = memory._adapter()
    removed = []
    delete_subject_original = adapter.delete_subject

    async def delete_subject(owner):
        removed.append(owner)
        if len(removed) == 1:
            from superline.integrations.base import Unavailable
            raise Unavailable("try again")
        await delete_subject_original(owner)

    monkeypatch.setattr(adapter, "delete_subject", delete_subject)
    assert client.post(DELETE, headers=deleted, json={"confirm": "true"}).status_code == 400
    assert client.get(BOOTSTRAP, headers=deleted).status_code == 200
    assert client.post(DELETE, headers=deleted, json={"confirm": True}).status_code == 202
    assert client.get(BOOTSTRAP, headers=deleted).status_code == 401
    assert client.post(RECOVER, headers=device(), json={"recovery_code": a["recovery_code"]}).status_code == 401
    assert client.post(DELETE, headers=deleted, json={"confirm": True}).json()["status"] == "deleted"
    assert removed == [patient, patient]
    assert client.post(DELETE, headers=deleted, json={"confirm": True}).json()["status"] == "deleted"
    assert client.post(ENROLL, headers=deleted).status_code == 401
    assert client.get(BOOTSTRAP, headers=kept).json()["patient"]["id"] == neighbor
    assert client.get(CODE, headers=kept).status_code == 200
    conn = db.connect()
    assert not any(purge.plan(conn, patient)["tables"].values())
    assert conn.execute("SELECT owner FROM installations WHERE owner=?", (patient,)).fetchone() is None
    assert conn.execute("SELECT owner FROM page_key_rotations WHERE owner=?", (patient,)).fetchone() is None
    assert not conn.execute("SELECT * FROM account_deletions").fetchall()
    assert conn.execute("SELECT note FROM custom_children WHERE doc_id=?", (patient,)).fetchone() is None
    assert conn.execute("SELECT note FROM custom_children WHERE doc_id=?", (neighbor,)).fetchone()[0] == "private"
    assert profile.get(neighbor)["address_as"] == "Test record"


def test_online_backup_retention_and_health(client, tmp_path, monkeypatch):
    backup_dir = tmp_path / "snapshots"
    monkeypatch.setenv("SUPERLINE_BACKUPS_DIR", str(backup_dir))
    assert client.get("/api/v1/health", headers=OPERATOR).json()["last_backup_at"] is None
    backup_dir.mkdir()
    expired = backup_dir / "superline-20000101T030000Z.db"
    expired.touch()
    timestamp = (datetime.now() - timedelta(days=8)).timestamp()
    os.utime(expired, (timestamp, timestamp))
    with closing(sqlite3.connect(CONFIG.db_path)) as source:
        assert source.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        source.execute("INSERT INTO meta VALUES ('backup_probe','committed')")
        source.commit()
        source.execute("UPDATE meta SET value='uncommitted' WHERE key='backup_probe'")
        subprocess.run([sys.executable, ROOT / "ops/backup.py", CONFIG.db_path, backup_dir], check=True)
    assert not expired.exists()
    packed, = backup_dir.glob("*.db.gz")
    snapshot = tmp_path / "restored.db"
    with gzip.open(packed, "rb") as src, snapshot.open("wb") as dst:
        shutil.copyfileobj(src, dst)
    with closing(sqlite3.connect(snapshot)) as conn:
        assert conn.execute("SELECT value FROM meta WHERE key='backup_probe'").fetchone() == ("committed",)
    status = client.get("/api/v1/health", headers=OPERATOR).json()
    assert status["db_size_bytes"] == CONFIG.db_path.stat().st_size
    assert status["disk_free_bytes"] > 0
    assert re.fullmatch(r".+\+00:00", status["last_backup_at"])


def test_legacy_hash_remains_usable_after_first_read_and_key_is_private(client):
    old, new = device(), device()
    enrolled = client.post(ENROLL, headers=old).json()
    original = enrolled["recovery_code"]
    conn = db.connect()
    conn.execute("UPDATE account_recovery SET code_ciphertext=NULL WHERE patient=?", (enrolled["patient_id"],))
    current = client.get(CODE, headers=old).json()["recovery_code"]
    assert current != original and client.get(CODE, headers=old).json()["recovery_code"] == current
    encrypted = conn.execute("SELECT code_ciphertext FROM account_recovery WHERE patient=?",
                             (enrolled["patient_id"],)).fetchone()[0]
    assert current.replace("-", "").encode() not in encrypted
    assert (CONFIG.secrets_dir / "account-recovery.key").stat().st_mode & 0o777 == 0o600
    result = client.post(RECOVER, headers=new, json={"recovery_code": original})
    assert result.status_code == 200 and result.json()["patient_id"] == enrolled["patient_id"]
    assert client.post(RECOVER, headers=device(), json={"recovery_code": current}).status_code == 401


def test_bootstrap_sends_voice_only_to_builds_that_handle_it(client):
    headers = device()
    assert client.post(ENROLL, headers=headers).status_code == 201
    old = client.get(BOOTSTRAP, headers=headers).json()
    assert "voice" not in old and old["medical_layer"]["enabled"] in (True, False)
    for build, sent in (("103", False), ("104", True), ("105", True), ("abc", False)):
        body = client.get(BOOTSTRAP, headers={**headers, "X-SuperLine-Build": build}).json()
        assert ("voice" in body) is sent, build
    assert client.get(BOOTSTRAP, headers={**headers, "X-SuperLine-Build": "104"}).json()["voice"]["realtime_url"].endswith(
        "/inputbase/voice-input/realtime")



def test_deletion_removes_only_this_patients_audit_rows(client):
    from superline.appapi import audit
    from tests.s1_support import call

    headers, other_headers = device(), device()
    patient = client.post(ENROLL, headers=headers).json()["patient_id"]
    other = client.post(ENROLL, headers=other_headers).json()["patient_id"]
    assert call(client, "patient_snapshot", headers=headers)["ok"]
    audit.record("realtime_call", patient=patient, call_id="rtc_test", outcome="hangup")
    audit.record("tool_call", patient=other, tool="patient_snapshot")
    log = CONFIG.home / "logs" / "superline.log"
    before = log.read_bytes().splitlines(keepends=True)
    retained = [line for line in before if other.encode() in line]
    assert retained and sum(patient.encode() in line for line in before) == 2
    rotated = log.with_suffix(".log.1")
    compressed = log.with_suffix(".log.2.gz")
    rotated.write_bytes(b"".join(before))
    compressed.write_bytes(gzip.compress(b"".join(before)))

    response = client.post(DELETE, headers=headers, json={"confirm": True})
    assert response.json()["status"] == "deleted"
    after = log.read_bytes()
    assert patient.encode() not in after
    assert all(line in after for line in retained)
    expected = b"".join(line for line in before if patient.encode() not in line)
    assert rotated.read_bytes() == gzip.decompress(compressed.read_bytes()) == expected
