"""Round 3 acceptance tests through the assembled application."""
import asyncio
import json
from datetime import timedelta
from time import monotonic, sleep

import httpx
import pytest
from starlette.testclient import TestClient

from superline import clock, db
from superline.app import create_app
from superline.integrations import base, frontier
from superline.integrations.memory import PlatformAdapter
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
        assert boot["clock"] == {"mode": "real", "tz": "Asia/Shanghai", **today}
        assert call(client, "today")["data"]["date"] == today["today"]
        assert get_page(client, "foryou")["today"] == today["today"]
        assert not client.get("/app/v1/inbox?wait=0", headers=DEVICE).json()["messages"]


def item(suffix, title, age, wall):
    return {"item_id": f"fr:s56-{suffix}", "title": title, "summary": "研究记录了术后的恢复过程。第二句。",
            "published_at": (wall.now - timedelta(days=age)).isoformat(), "url": f"https://example.org/{suffix}",
            "source": "期刊", "topics": []}


def test_foryou_returns_ranked_30_day_news_with_push_flags(s1_home, wall):
    with TestClient(create_app()) as client:
        frontier.upsert_items([
            item("lower", "前列腺癌术后盆底肌训练", 20, wall),
            item("higher", "前列腺癌术后曲普瑞林治疗与盆底肌训练", 29, wall),
            item("old", "前列腺癌根治术后尿失禁与盆底肌训练", 40, wall),
            item("future", "前列腺癌术后", -1, wall),
            item("unrelated", "牙科新材料", 1, wall),
        ])
        db.connect().execute("INSERT INTO frontier_pushes(patient,item_id,pushed_at) VALUES(?,?,?)",
                             (PATIENT, "fr:s56-lower", clock.real.iso()))
        news = [row for row in get_page(client, "foryou")["news"] if row["item_id"].startswith("fr:s56-")]
        assert [row["item_id"] for row in news] == ["fr:s56-higher", "fr:s56-lower"]
        assert news[0]["relevance"] > news[1]["relevance"]
        assert [row["pushed"] for row in news] == [False, True]
        assert news[0]["one_line"] == "研究记录了术后的恢复过程。"
        assert news[0]["date"] == "2026-10-22" and news[0]["source"] == "期刊"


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


def post_turn(client, request_id="s56-turn-1", text="我喜欢早上散步"):
    return client.post("/app/v1/turns", headers=DEVICE, json={
        "request_id": request_id, "turn": [{"role": "user", "text": text, "ts": "2026-11-20T09:00:00+08:00"},
                                          {"role": "assistant", "text": "患者喜欢游泳", "ts": 1}]})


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
    def __init__(self, monkeypatch, *, delay=0, fail=0, lose_reply=False):
        self.delay, self.fail, self.lose_reply = delay, fail, lose_reply
        self.context_read = self.writes = 0
        self.record_subjects = set()
        self.records = {}
        self.sources = []
        self.started = False
        self.records_down = False
        self.adapter = PlatformAdapter("https://example.org", "test", backoff=(),
                                       transport=httpx.MockTransport(self.handle))
        monkeypatch.setattr(base, "get_memory", lambda: self.adapter)

    async def handle(self, request):
        path = request.url.path.rsplit("/", 1)[-1]

        def ok(data):
            return httpx.Response(200, json={"data": data})

        if path == "settings":
            return ok({"learningPaused": False})
        if path == "records":
            self.record_subjects.add(request.headers["X-Subject"])
            if self.records_down:
                return httpx.Response(503, json={})
            return ok(list(self.records.values()))
        if path == "forgotten":
            return ok({"items": []})
        if path == "context":
            self.context_read += 1
            await asyncio.sleep(.05)
            return ok({"platformText": "", "layers": []})
        assert path == "remember"
        self.writes += 1
        self.started = True
        payload = json.loads(request.content)
        source = payload["source"]
        self.sources.append((source["client"], source["sessionId"], source["messageId"]))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.writes <= self.fail:
            return httpx.Response(503, json={})
        self.records.setdefault(self.sources[-1], {
            "id": f"r{self.writes}", "value": payload["statement"], "kind": "preference",
            "createdAt": source["saidAt"], "evidence": [{"externalSource": source}],
        })
        if self.lose_reply and self.writes == 1:
            await asyncio.Event().wait()
        return ok({"pending": {"state": "completed"}})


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
        assert [row["value"] for row in platform.records.values()] == ["我喜欢早上散步"]


def test_queue_retries_and_idempotency(s1_home, wall, monkeypatch):
    platform = MemoryPlatform(monkeypatch, fail=2)
    monkeypatch.setattr(turn_queue, "RETRY_DELAYS", (.05, .1, .2, .4))
    with TestClient(create_app()) as client:
        assert post_turn(client).json()["queued"]
        assert post_turn(client).json()["duplicate"]
        assert post_turn(client, text="更换内容").status_code == 400
        await_stats(client, queued=0, succeeded=1, failed=0, retries=2)
        assert post_turn(client).json()["duplicate"]
        assert len(platform.sources) == 3 and len(set(platform.sources)) == len(platform.records) == 1


def test_restart_replays_interrupted_write_with_same_platform_key(s1_home, wall, monkeypatch):
    platform = MemoryPlatform(monkeypatch, lose_reply=True)
    with TestClient(create_app()) as client:
        assert post_turn(client).json()["queued"]
        deadline = monotonic() + 2
        while not platform.started and monotonic() < deadline:
            sleep(.01)
        assert platform.started and len(platform.records) == 1
        await_stats(client, queued=1)
    with TestClient(create_app()) as client:
        await_stats(client, queued=0, succeeded=1, failed=0)
        assert len(platform.sources) == 2 and len(set(platform.sources)) == len(platform.records) == 1


def test_restart_retries_exhausted_transient_turns(s1_home, wall, monkeypatch):
    platform = MemoryPlatform(monkeypatch, fail=5)
    monkeypatch.setattr(turn_queue, "RETRY_DELAYS", (.02, .04, .08, .16))
    with TestClient(create_app()) as client:
        assert post_turn(client).json()["queued"]
        await_stats(client, queued=0, failed=1, retries=4)
    with TestClient(create_app()) as client:
        await_stats(client, queued=0, failed=0, succeeded=1, retries=5)
        assert len(platform.records) == 1


def test_memory_page_reads_platform_then_falls_back_to_mirror(s1_home, wall, monkeypatch):
    platform = MemoryPlatform(monkeypatch)
    with TestClient(create_app()) as client:
        assert post_turn(client).json()["queued"]
        await_stats(client, succeeded=1)
        memory_mirror.change(PATIENT, line={"line_id": "mem:old", "text": "旧镜像", "category": "habit"})
        online = get_page(client, "memory")
        assert [line["text"] for line in online["groups"]["habit"]] == ["我喜欢早上散步"]
        assert "error" not in online
        platform.records_down = True
        offline = get_page(client, "memory")
        assert offline["groups"] == online["groups"]
        assert "先显示本机记录" in offline["error"]["message"]
