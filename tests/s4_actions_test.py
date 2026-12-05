import json
from time import monotonic, sleep

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from superline import auth, clock, db, ledger
from superline.config import CONFIG
from superline.integrations import base, frontier, memory
from superline.tools import trials
from superline.integrations.base import Unavailable
from superline import pages
SURGERY_NAME = "机器人辅助根治性前列腺切除术"

PATIENT = "P000043"
NEWS = [{"item_id": "fr:a1", "title": "术后恢复研究", "one_line": "研究观察了术后患者。",
         "source": "示例医学期刊", "url": "https://example.org/a1", "date": "2026-11-17",
         "relevance": 6, "pushed": True}]
TRIALS = [{"recruiting": "正在招人", "fit_status": "unknown", "trial_id": "NCT04972669", "title": "前列腺癌术后研究", "why": ["已经接受前列腺手术"],
           "unknown": ["还缺最近的检查结果"], "next_step": "想细看，点同意。", "match": None}]


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(CONFIG, "secrets_dir", tmp_path / "tokens")
    monkeypatch.setattr(CONFIG, "home", tmp_path)
    clock.init("2026-11-18T08:00:00+08:00")
    with db.tx() as conn:
        ledger.store_batch(conn, [], PATIENT, {"point_182": SURGERY_NAME}, "2026-08-23", "doc")
    async def relevant_news(patient):
        return NEWS, None, False

    monkeypatch.setattr(frontier, "personal_news", relevant_news)
    monkeypatch.setattr(trials, "trials_view", lambda patient, **kw: {"trials": TRIALS, "notice": "能不能参加，最后由研究医生定"})
    monkeypatch.setattr(pages.trials_catalogue, "patient_conditions", lambda patient: {"prostate_cancer"})
    return Starlette(routes=pages.routes())


def token(ttl=3600):
    return auth.mint_page_token(PATIENT, ttl_s=ttl)


def test_memory_remember_route_removed_and_list_forget_restore_edit(app, monkeypatch):
    adapter = memory.FakeAdapter()
    monkeypatch.setattr(base, "get_memory", lambda: adapter)
    with TestClient(app) as client:
        assert client.get("/m/api/memory").status_code == 401
        assert client.get("/m/api/memory", params={"t": token(-1)}).status_code == 401
        assert client.post("/m/api/memory/remember", params={"t": token()}, json={"text": "喜欢早上散步"}).status_code == 404
        client.portal.call(pages.memory.remember_line, PATIENT, "喜欢早上散步", "habit", "我喜欢早上散步")
        listed = client.get("/m/api/memory", params={"t": token()}).json()
        assert [(item["text"], item["said"]) for item in listed["items"]] == [("喜欢早上散步", "you")]
        line = listed["groups"]["habit"][0]
        assert line["text"] == "喜欢早上散步"
        assert line["source"] == {"date": "2026-11-18", "text": "我喜欢早上散步"}

        forgotten = client.post("/m/api/memory/forget", json={"line_id": line["line_id"]})
        assert forgotten.status_code == 200 and forgotten.json()["ok"] is True
        listed = client.get("/m/api/memory").json()
        assert listed["groups"]["habit"] == []
        assert listed["forgotten"][0]["line_id"] == line["line_id"]
        assert listed["forgotten"][0]["restorable"] is True

        restored = client.post("/m/api/memory/restore", json={"line_id": line["line_id"]})
        assert restored.status_code == 200 and restored.json()["ok"] is True
        assert client.get("/m/api/memory").json()["groups"]["habit"][0]["text"] == "喜欢早上散步"

        edited = client.post("/m/api/memory/edit", json={
            "line_id": line["line_id"], "text": "喜欢傍晚散步", "source_text": "我喜欢傍晚散步"})
        assert edited.status_code == 200, edited.text
        listed = client.get("/m/api/memory").json()
        assert [row["text"] for row in listed["groups"]["habit"]] == ["喜欢傍晚散步"]
        assert [row["line_id"] for row in listed["forgotten"]] == [line["line_id"]]


def test_memory_edit_accepts_replacement_before_forgetting_old_line(app, monkeypatch):
    calls = []

    class Adapter:
        async def list(self, patient):
            assert patient == PATIENT
            return {"groups": {"doing": [
                {"line_id": "mem:old", "text": "周一上午复诊", "category": "doing"}
            ]}, "forgotten": []}

        async def forget(self, patient, line_id, text):
            calls.append(("forget", patient, line_id))
            return {"line_id": line_id, "restorable": True}

        async def remember(self, patient, text, category, source_text, **kwargs):
            calls.append(("remember", patient, text, category, source_text))
            return {"line_id": "mem:new", "text": text, "category": category}

    monkeypatch.setattr(base, "get_memory", lambda: Adapter())
    with TestClient(app) as client:
        response = client.post("/m/api/memory/edit", params={"t": token()}, json={
            "line_id": "mem:old", "text": "周四上午复诊", "category": "doing", "source_text": "我想周四上午复诊"})
    assert response.status_code == 200
    assert calls == [("remember", PATIENT, "周四上午复诊", "doing", "我想周四上午复诊"),
                     ("forget", PATIENT, "mem:old")]


@pytest.mark.parametrize("path,payload", [
    ("/m/api/memory/forget", {"line_id": "mem:old"}),
    ("/m/api/memory/restore", {"line_id": "mem:old"}),
    ("/m/api/memory/edit", {"line_id": "mem:old", "text": "新内容"}),
    ("/m/api/foryou/feedback", {"item_id": "fr:a1"}),
])
def test_write_apis_require_valid_token(app, path, payload):
    with TestClient(app) as client:
        assert client.post(path, json=payload).status_code == 401
        assert client.post(path, params={"t": token(-1)}, json=payload).status_code == 401


def test_foryou_data_has_sources_disclaimers_and_trial_notice(app):
    with TestClient(app) as client:
        data = client.get("/m/api/foryou", params={"t": token()}).json()
    assert data["news"] == NEWS and data["news_timed_out"] is False
    assert data["trials"] == TRIALS
    assert "disclaimer" not in data
    assert "能不能参加，最后由研究医生定" in data["notice"]


def test_feedback_uses_frontier_logic_and_updates_push_row(app):
    conn = db.connect()
    conn.execute("INSERT INTO frontier_items(item_id,raw_json,fetched_at) VALUES (?,?,?)",
                 ("fr:a1", json.dumps({"item_id": "fr:a1", "title": "术后恢复研究", "source": "期刊",
                                       "url": "https://example.org/a1", "published_at": "2026-11-17"}), clock.iso()))
    db.connect().execute("INSERT INTO frontier_pushes(patient,item_id,pushed_at,feedback) VALUES (?,?,?,NULL)",
                            (PATIENT, "fr:a1", clock.iso()))
    db.connect().execute("INSERT INTO frontier_push_meta(patient,item_id,topic,sentences_json) VALUES (?,?,?,?)",
                            (PATIENT, "fr:a1", "recovery", json.dumps([NEWS[0]["one_line"]], ensure_ascii=False)))
    with TestClient(app) as client:
        response = client.post("/m/api/foryou/feedback", params={"t": token()}, json={"item_id": "fr:a1"})
        assert response.status_code == 200, response.text
        assert response.json()["result"]["topic"] == "recovery"
    row = conn.execute("SELECT feedback FROM frontier_pushes WHERE patient=? AND item_id=?", (PATIENT, "fr:a1")).fetchone()
    assert row["feedback"] == "not_this_kind"
    assert "recovery" in frontier.blocked_topics(PATIENT)


def test_unavailable_memory_does_not_invent_lines(app, monkeypatch):
    class Down:
        async def list(self, patient):
            raise Unavailable("down")

    monkeypatch.setattr(base, "get_memory", lambda: Down())
    with TestClient(app) as client:
        response = client.get("/m/api/memory", params={"t": token()})
        deadline = monotonic() + 1
        while response.json()["syncing"] and monotonic() < deadline:
            sleep(.01)
            response = client.get("/m/api/memory?poll=1")
    assert response.status_code == 200
    assert response.json()["groups"] == {"about": [], "habit": [], "doing": []}
    assert response.json()["syncing"] is False
    assert response.json()["error"]["message"] == "这页没打开"
