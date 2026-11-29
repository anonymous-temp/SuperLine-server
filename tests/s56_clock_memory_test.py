"""Round 3 acceptance tests through the assembled application."""
import asyncio
import json
import threading
from datetime import timedelta
from functools import cached_property
from time import monotonic, sleep

import httpx
import pytest
from starlette.testclient import TestClient

from superline import clock, db
from superline.app import create_app
from superline.integrations import base, frontier
from superline.integrations.memory import PlatformAdapter
from superline.population.state import Population
from superline.tools import memory, memory_mirror, turn_queue
from tests.c2_frontier_test_support import deepseek_transport
from tests.s1_support import DEVICE, OPERATOR, OTHER, PATIENT, call, s1_home


@pytest.fixture
def wall(wall_clock):
    wall_clock.set("2026-11-20T09:00:00+08:00")
    return wall_clock


def get_page(client, page):
    link = client.get("/app/v1/page-link", headers=DEVICE, params={"page": page}).json()["url"]
    return client.get(f"/m/api/{page}?" + link.split("?", 1)[1]).json()


def test_time_machine_changes_star_map_and_leaves_patient_clock_and_reminders_alone(s1_home, wall):
    with TestClient(create_app()) as client:
        old_sim = client.get("/api/v1/snapshot", headers=OPERATOR).json()["today"]
        call(client, "reminder_set", {"request_id": "s56-reminder", "at": "2026-11-21T09:00:00+08:00", "text": "出门"})
        response = client.post("/api/v1/clock", headers=OPERATOR, json={"advance_days": 4, "rate": 30})
        assert response.is_success and response.json()["today"] > old_sim
        assert client.get("/api/v1/snapshot", headers=OPERATOR).json()["today"] > old_sim
        today = client.get("/app/v1/today", headers=DEVICE).json()
        assert today == {"server_time": "2026-11-20T09:00:00+08:00", "today": "2026-11-20"}
        boot = client.get("/app/v1/bootstrap", headers=DEVICE).json()
        phone_clock = boot["clock"]
        expected_clock = {"mode": "real", "tz": "Asia/Shanghai", **today}
        assert {key: phone_clock[key] for key in expected_clock} == expected_clock
        assert phone_clock["date_table"][0] == "11-20 周五（今天、本周五）"
        assert call(client, "today")["data"]["date"] == today["today"]
        assert get_page(client, "foryou")["today"] == today["today"]
        assert not client.get("/app/v1/inbox?wait=0", headers=DEVICE).json()["messages"]


def item(suffix, title, age, wall):
    return {"item_id": f"fr:s56-{suffix}", "title": title, "summary": "研究记录了术后的恢复过程。第二句。",
            "published_at": (wall.now - timedelta(days=age)).isoformat(), "url": f"https://example.org/{suffix}",
            "source": "期刊", "topics": []}


def test_foryou_returns_only_relevant_30_day_news_with_push_flags(s1_home, wall):
    with TestClient(create_app()) as client:
        frontier.upsert_items([
            item("lower", "前列腺癌术后盆底肌训练", 20, wall),
            item("higher", "前列腺癌术后曲普瑞林治疗与盆底肌训练", 29, wall),
            item("old", "前列腺癌根治术后尿失禁与盆底肌训练", 40, wall),
            item("future", "前列腺癌术后", -1, wall),
            item("unrelated", "牙科新材料", 1, wall),
        ])
        profile = frontier.profile_for(PATIENT)
        for key in ("higher", "lower"):
            frontier._save_col(f"fr:s56-{key}", "relevance_json", {
                frontier._relevance_key(profile, []): {"yes": True, "similar": False, "why": "有关"}})
        db.connect().execute("INSERT INTO frontier_pushes(patient,item_id,pushed_at) VALUES(?,?,?)",
                             (PATIENT, "fr:s56-lower", clock.real.iso()))
        get_page(client, "foryou")
        news = [row for row in client.get("/m/api/foryou?all=news").json()["news"] if row["item_id"].startswith("fr:s56-")]
        assert [row["item_id"] for row in news] == ["fr:s56-lower", "fr:s56-higher"]
        assert all(row["relevance"] == 1.0 for row in news)
        assert [row["pushed"] for row in news] == [True, False]
        assert news[1]["one_line"] == "研究记录了术后的恢复过程。"
        assert news[1]["date"] == "2026-10-22" and news[1]["source"] == "期刊"


async def test_one_push_per_wall_day_and_quiet_boundaries(s1_home, wall, monkeypatch):
    from superline.ledger.seed import seed

    seed()
    monkeypatch.setattr(frontier, "_llm_transport", deepseek_transport())
    frontier.upsert_items(await frontier.FakeAdapter().recent(None))
    wall.now = wall.now.replace(hour=7, minute=29)
    assert not await frontier.push_cycle(PATIENT)
    wall.now = wall.now.replace(minute=30)
    sent = await asyncio.gather(frontier.push_cycle(PATIENT), frontier.push_cycle(PATIENT))
    assert sum(map(len, sent)) == 1
    wall.now = wall.now.replace(hour=21, minute=59)
    assert not await frontier.push_cycle(PATIENT)
    wall.now = (wall.now + timedelta(days=1)).replace(hour=22, minute=0)
    assert not await frontier.push_cycle(PATIENT)
    wall.now = wall.now + timedelta(hours=9, minutes=30)
    assert len(await frontier.push_cycle(PATIENT)) == 1


def post_turn(client, request_id="s56-turn-1", text="我喜欢早上散步", *, turn=None):
    if turn is None:
        turn = [{"role": "user", "text": text, "ts": "2026-11-20T09:00:00+08:00"},
                {"role": "assistant", "text": "患者喜欢游泳", "ts": 1}]
    return client.post("/app/v1/turns", headers=DEVICE, json={"request_id": request_id, "turn": turn})


def await_stats(client, **expected):
    deadline = monotonic() + 14
    while monotonic() < deadline:
        res = client.get("/api/v1/memory/stats", headers=OPERATOR)
        assert res.status_code == 200
        stats = res.json()
        if all(stats[key] == value for key, value in expected.items()):
            return stats
        sleep(.02)
    pytest.fail(f"memory stats did not reach {expected}: {stats}")


class MemoryPlatform:
    def __init__(self, monkeypatch, *, delay=0, create_failures=0, confirm_failures=0,
                 lost_reply=None, replay_code="memory_not_pending"):
        self.delay = delay
        self.create_failures = create_failures
        self.confirm_failures = confirm_failures
        self.lost_reply = lost_reply
        self.replay_code = replay_code
        self.context_read = 0
        self.record_subjects = set()
        self.records = {}
        self.episode_requests = []
        self.candidates = {}
        self.confirm_requests = []
        self.confirmed = set()
        self.remember_requests = []
        self.records_down = False
        self.adapter = PlatformAdapter("https://example.org", "test", backoff=(),
                                       transport=httpx.MockTransport(self.handle))
        monkeypatch.setattr(base, "get_memory", lambda: self.adapter)

    async def handle(self, request):
        path = request.url.path.removeprefix(self.adapter.BASE_PATH)

        def ok(data, status=200):
            return httpx.Response(status, json={"data": data})

        def down():
            return httpx.Response(503, json={"code": "memory_engine_unavailable"})

        if path == "/settings":
            return ok({"learningPaused": False})
        if path == "/recall":
            if self.records_down:
                return down()
            query = json.loads(request.content)["query"]
            return ok({"items": [{"id": record["id"], "content": record["value"], "kind": record["kind"]}
                                 for record in self.records.values() if query in record.get("value", "")]})
        if path == "/records":
            self.record_subjects.add(request.headers["X-Subject"])
            return down() if self.records_down else ok(list(self.records.values()))
        if path == "/forgotten":
            return ok({"items": []})
        if path == "/context":
            self.context_read += 1
            await asyncio.sleep(.05)
            return ok({"platformText": "", "layers": []})

        payload = json.loads(request.content)
        if path == "/episodes":
            self.episode_requests.append(payload)
            attempt = len(self.episode_requests)
            if self.delay:
                await asyncio.sleep(self.delay)
            if attempt <= self.create_failures:
                return down()
            candidate = f"cand-{attempt}"
            self.candidates[candidate] = payload["messages"]
            if attempt == 1 and self.lost_reply == "episode":
                await asyncio.Event().wait()
            return ok({"episodeId": f"ep-{attempt}", "candidateId": candidate,
                       "state": "pending_confirmation", "proposed": 1, "pending": 1, "extracted": 0,
                       "confirm": {"path": f"{self.adapter.BASE_PATH}/notes/{candidate}/confirm",
                                   "expectedRevision": 7}}, 202)
        if path.startswith("/notes/") and path.endswith("/confirm"):
            candidate = path.split("/")[2]
            assert candidate in self.candidates and payload == {"expectedRevision": 7}
            self.confirm_requests.append(candidate)
            if len(self.confirm_requests) <= self.confirm_failures:
                return down()
            if candidate in self.confirmed:
                error = {"code": self.replay_code} if self.replay_code else "The candidate is no longer pending."
                return httpx.Response(409, json={"error": error})
            self.confirmed.add(candidate)
            if self.lost_reply == "confirm":
                await asyncio.Event().wait()
            return ok({"id": candidate, "revision": 8, "status": "active",
                       "admission": {"candidateId": candidate, "revision": 8, "state": "queued"}})
        assert path == "/remember"
        self.remember_requests.append(payload)
        source = payload["source"]
        self.records[source["messageId"]] = {
            "id": f"r{len(self.remember_requests)}", "value": payload["statement"], "kind": "preference",
            "createdAt": source["saidAt"], "evidence": [{"externalSource": source}],
        }
        return ok({"pending": {"id": source["messageId"], "text": payload["statement"],
                               "at": source["saidAt"], "state": "completed"},
                   "source": source, "storage": "directly_stated"})


def test_turn_with_requests_submits_filtered_episode_without_remember(s1_home, wall, monkeypatch):
    platform = MemoryPlatform(monkeypatch)
    requests = ["帮我约 12 月 11 日上午的抽血", "有没有适合我的临床试验", "我喜欢早上散步"]
    turn = [{"role": "user", "text": text, "ts": clock.real.iso()} for text in requests]
    turn.extend([{"role": "assistant", "text": "患者喜欢游泳", "ts": clock.real.iso()},
                 {"role": "user", "text": "今天用了 2 片垫", "ts": clock.real.iso()}])
    with TestClient(create_app()) as client:
        assert post_turn(client, turn=turn).json()["queued"]
        await_stats(client, queued=0, succeeded=1)
        assert platform.episode_requests == [{
            "sessionId": "sl-P000043-20261120",
            "messages": [{"role": "user", "text": text} for text in [*requests, "今天用了 2 片垫"]],
        }]
        assert platform.confirm_requests == ["cand-1"]
        assert platform.remember_requests == []


def test_slow_platform_write_returns_202_under_200ms_and_survives_read_timeout(s1_home, wall, monkeypatch):
    platform = MemoryPlatform(monkeypatch, delay=10)
    monkeypatch.setattr(memory, "PLATFORM_TIMEOUT", .01)
    with TestClient(create_app()) as client:
        start = monotonic()
        response = post_turn(client)
        assert monotonic() - start < .2
        assert response.status_code == 202 and response.json()["queued"] is True
        assert client.get("/app/v1/bootstrap", headers=OTHER).is_success
        with pytest.raises(memory.PlatformTimeout):
            client.portal.call(memory.open_context, PATIENT)
        assert await_stats(client, queued=0, succeeded=1, failed=0)["success_rate"] == 1
        assert platform.context_read == 1
        assert "P000044" in platform.record_subjects
        assert platform.confirmed == {"cand-1"}


def test_queue_retries_confirmation_without_recreating_candidate(s1_home, wall, monkeypatch):
    platform = MemoryPlatform(monkeypatch, confirm_failures=2)
    monkeypatch.setattr(turn_queue, "RETRY_DELAYS", (.05, .1, .2, .4))
    with TestClient(create_app()) as client:
        assert post_turn(client).json()["queued"]
        assert post_turn(client).json()["duplicate"]
        assert post_turn(client, text="更换内容").status_code == 400
        await_stats(client, queued=0, succeeded=1, failed=0, retries=2)
        assert post_turn(client).json()["duplicate"]
        assert len(platform.episode_requests) == 1 and platform.confirm_requests == ["cand-1"] * 3


@pytest.mark.parametrize("replay_code", ["memory_not_pending", "note_already_confirmed", None])
def test_restart_confirms_checkpointed_episode_after_lost_confirm_reply(s1_home, wall, monkeypatch, replay_code):
    platform = MemoryPlatform(monkeypatch, lost_reply="confirm", replay_code=replay_code)
    with TestClient(create_app()) as client:
        assert post_turn(client).json()["queued"]
        deadline = monotonic() + 2
        while not platform.confirmed and monotonic() < deadline:
            sleep(.01)
        assert platform.confirmed == {"cand-1"}
        await_stats(client, queued=1)
        stored = db.connect().execute("SELECT candidate FROM memory_turn_queue WHERE request_id='s56-turn-1'").fetchone()
        assert json.loads(stored["candidate"]) == {
            "episode_id": "ep-1", "candidate_id": "cand-1",
            "confirm_path": "/api/agent-memory/v1/notes/cand-1/confirm", "expected_revision": 7,
        }
    with TestClient(create_app()) as client:
        await_stats(client, queued=0, succeeded=1, failed=0)
        assert len(platform.episode_requests) == 1 and platform.confirm_requests == ["cand-1"] * 2


def test_timeout_without_episode_reply_resends_and_confirms_only_new_candidate(s1_home, wall, monkeypatch):
    platform = MemoryPlatform(monkeypatch, lost_reply="episode")
    monkeypatch.setattr(memory, "WRITE_TIMEOUT", .1)
    monkeypatch.setattr(turn_queue, "RETRY_DELAYS", (.05, .1, .2, .4))
    with TestClient(create_app()) as client:
        assert post_turn(client).json()["queued"]
        await_stats(client, queued=0, succeeded=1, failed=0, retries=1)
        assert len(platform.episode_requests) == 2
        assert set(platform.candidates) == {"cand-1", "cand-2"}
        assert platform.confirm_requests == ["cand-2"]


def test_restart_retries_exhausted_transient_turns(s1_home, wall, monkeypatch):
    platform = MemoryPlatform(monkeypatch, create_failures=5)
    monkeypatch.setattr(turn_queue, "RETRY_DELAYS", (.02, .04, .08, .16))
    with TestClient(create_app()) as client:
        assert post_turn(client).json()["queued"]
        await_stats(client, queued=0, failed=1, retries=4)
    with TestClient(create_app()) as client:
        await_stats(client, queued=0, failed=0, succeeded=1, retries=5)
        assert len(platform.episode_requests) == 6 and platform.confirm_requests == ["cand-6"]


def test_explicit_remember_tool_stays_and_page_write_is_removed(s1_home, wall, monkeypatch):
    platform = MemoryPlatform(monkeypatch)
    with TestClient(create_app()) as client:
        result = call(client, "mem_remember", {"request_id": "s56b-remember", "text": "我喜欢早上散步"})
        assert result["data"]["status"] == "remembered"
        get_page(client, "memory")
        response = client.post("/m/api/memory/remember", json={"text": "我不吃辣"})
        assert response.status_code == 404
        assert [item["statement"] for item in platform.remember_requests] == ["我喜欢早上散步"]
        assert platform.episode_requests == []


def test_startup_migrates_existing_queue_and_submits_pending_turn(s1_home, wall, monkeypatch):
    platform = MemoryPlatform(monkeypatch)
    conn = db.connect()
    conn.execute("""CREATE TABLE memory_turn_queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        patient TEXT NOT NULL, request_id TEXT NOT NULL, messages TEXT,
        status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt REAL NOT NULL, UNIQUE(patient, request_id)
    )""")
    conn.execute("INSERT INTO memory_turn_queue(patient,request_id,messages,next_attempt) VALUES (?,?,?,0)",
                 (PATIENT, "s56-legacy", json.dumps([
                     {"role": "user", "text": "我喜欢早上散步", "ts": clock.real.iso()},
                 ])))
    with TestClient(create_app()) as client:
        await_stats(client, queued=0, succeeded=1)
        assert len(platform.episode_requests) == 1 and platform.confirm_requests == ["cand-1"]


def test_memory_page_reads_mirror_then_refreshes_from_platform(s1_home, wall, monkeypatch):
    platform = MemoryPlatform(monkeypatch)
    roster_query = Population.detail_patient_ids.func
    reads_on_owner = []

    def read_roster(state):
        reads_on_owner.append(state.conn is db.connect())
        return roster_query(state)

    roster = cached_property(read_roster)
    roster.__set_name__(Population, "detail_patient_ids")
    monkeypatch.setattr(Population, "detail_patient_ids", roster)

    def settled(client):
        deadline = monotonic() + 2
        while (result := client.get("/m/api/memory?poll=1").json())["syncing"]:
            assert monotonic() < deadline
            sleep(.01)
        return result

    with TestClient(create_app()) as client:
        result = call(client, "mem_remember", {"request_id": "s56b-mirror", "text": "我喜欢早上散步"})
        assert result["data"]["status"] == "remembered"
        memory_mirror.change(PATIENT, line={"line_id": "mem:old", "text": "旧镜像", "category": "habit"},
                             old_id=result["data"]["line_id"])
        assert get_page(client, "memory")["syncing"]
        online = settled(client)
        assert [line["text"] for line in online["groups"]["habit"]] == ["我喜欢早上散步"]
        assert "error" not in online
        platform.records_down = True
        assert get_page(client, "memory")["syncing"]
        offline = settled(client)
        assert offline["groups"] == online["groups"]
        assert offline["error"]["message"] == "这页没打开"
        assert reads_on_owner == [True]


def test_memory_stats_require_linked_record_readback(s1_home, wall, monkeypatch):
    from superline.tools import turn_queue

    platform = MemoryPlatform(monkeypatch)
    original = platform.handle
    confirming = threading.Event()
    release = threading.Event()

    async def handle(request):
        path = request.url.path.removeprefix(platform.adapter.BASE_PATH)
        if path.endswith("/confirm"):
            confirming.set()
            while not release.is_set():
                await asyncio.sleep(.01)
            platform.confirm_requests.append(path.split("/")[2])
            return httpx.Response(200, json={"data": {"revision": 8, "admission": {
                "state": "completed", "recordIds": ["r-turn"],
            }}})
        return await original(request)

    monkeypatch.setattr(platform.adapter, "_transport", httpx.MockTransport(handle))
    monkeypatch.setattr(turn_queue, "VERIFY_DELAYS", (.1, .15, .2, .3, .4))
    with TestClient(create_app()) as client:
        assert post_turn(client).status_code == 202
        try:
            assert confirming.wait(2)
            await_stats(client, enqueued=1, platform_accepted=1, platform_confirmed=0, readable=0)
        finally:
            release.set()
        await_stats(client, enqueued=1, platform_accepted=1, platform_confirmed=1, readable=0)
        platform.records["other"] = {"id": "r-other", "value": "其他记忆", "status": "active"}
        platform.records["linked"] = {"id": "r-turn", "value": "喜欢散步", "status": "active"}
        await_stats(client, enqueued=1, platform_accepted=1, platform_confirmed=1, readable=1)
        assert platform.confirm_requests == ["cand-1"]
