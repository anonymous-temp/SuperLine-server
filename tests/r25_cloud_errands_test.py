"""R25: cloud errands (docs/design/cloud-local-phones.md, P0) — the queue, the executor/person split, the handover, the
step limit, stop, frames only while watched, and what a step carries to the cloud phone."""
import json
import time

import pytest

from superline import auth, db, errands, profile
from superline.config import CONFIG
from tests.s1_support import DEVICE, client, s1_home  # noqa: F401
from tests.test_accounts import device

BOOT = "/app/v1/bootstrap"
NEW_BUILD = {"X-SuperLine-Build": "106"}
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 200


@pytest.fixture
def wall(monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(errands, "_wall", lambda: now[0])
    return now


def enroll(client):
    headers = device()
    response = client.post("/app/v1/enroll", headers=headers)
    assert response.status_code == 201
    return headers, response.json()["patient_id"]


def executor(client, label="云手机一号"):
    """An executor as the operator makes it: a service account, taken over by the cloud phone's app with the code."""
    account, code = errands.create_executor(label)
    headers = device()
    recovered = client.post("/app/v1/recover", headers=headers, json={"recovery_code": code})
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["patient_id"] == account
    return headers, account


def online(client, headers):
    assert client.get("/app/v1/inbox?since=0&wait=0", headers=headers).status_code == 200


def start(client, headers, request_id="req-cloud-0001", goal="在美团外卖上找评分高的烤串店，比较三家", title="找烤串店"):
    return client.post("/app/v1/errands", headers=headers, json={"request_id": request_id, "goal": goal, "title": title})


def steps_in_inbox(client, headers):
    return [row for row in client.get("/app/v1/inbox?since=0&wait=0", headers=headers).json()["messages"]
            if row["kind"] == "errand_step"]


def test_bootstrap_offers_cloud_errands_only_to_new_builds_once_an_executor_is_enrolled(client, monkeypatch):
    person, _ = enroll(client)
    assert "cloud_errands" not in client.get(BOOT, headers={**person, **NEW_BUILD}).json()
    cloud, account = executor(client)
    assert client.get(BOOT, headers={**person, **NEW_BUILD}).json()["cloud_errands"] == {"enabled": True}
    for build in ("", "104", "105"):
        assert "cloud_errands" not in client.get(BOOT, headers={**person, "X-SuperLine-Build": build}).json()
    own = client.get(BOOT, headers={**cloud, **NEW_BUILD}).json()
    assert own["executor"] == {"label": "云手机一号", "frame": errands.FRAME}
    assert own["medical_layer"]["enabled"] is False
    assert own["patient"]["id"] == account and "cloud_errands" not in own
    monkeypatch.setattr(CONFIG, "cloud_errands", False)
    assert "cloud_errands" not in client.get(BOOT, headers={**person, **NEW_BUILD}).json()
    # Not a patient: background work that walks every patient leaves the service account out.
    assert account not in auth.device_patients()


def test_people_and_executors_cannot_use_each_others_routes(client):
    person, _ = enroll(client)
    other, _ = enroll(client)
    cloud, _ = executor(client)
    online(client, cloud)
    errand = start(client, person).json()["errand"]["id"]
    for method, path in (("post", f"/app/v1/executor/steps/{errand}/start"), ("get", f"/app/v1/executor/steps/{errand}/control"),
                         ("post", f"/app/v1/executor/steps/{errand}/finish")):
        reply = getattr(client, method)(path, headers=person, **({"json": {"status": "completed"}} if method == "post" else {}))
        assert reply.status_code == 403 and reply.json()["error"]["code"] == "executor_only"
    for method, path in (("post", "/app/v1/errands"), ("get", f"/app/v1/errands/{errand}"),
                         ("post", f"/app/v1/errands/{errand}/stop")):
        reply = getattr(client, method)(path, headers=cloud, **({"json": {}} if method == "post" else {}))
        assert reply.status_code == 403 and reply.json()["error"]["code"] == "person_only"
    # A person sees only their own steps; a stranger's id reads as not found.
    assert client.get(f"/app/v1/errands/{errand}", headers=other).status_code == 404
    assert client.post(f"/app/v1/errands/{errand}/stop", headers=other).status_code == 404
    assert client.get(f"/app/v1/errands/{errand}/frame", headers=other).status_code == 404
    assert client.post("/app/v1/executor/steps/err_0000000000000000/start", headers=cloud).status_code == 409
    assert client.get("/app/v1/errands", headers=DEVICE).status_code == 405
    assert client.post("/app/v1/errands", headers={"Authorization": "Bearer nope"}, json={}).status_code == 401


def test_a_step_runs_on_the_executor_and_hands_over(client):
    person, patient = enroll(client)
    profile.put(patient, "address_as", "王阿姨", "test")
    cloud, account = executor(client)
    online(client, cloud)
    created = start(client, person)
    assert created.status_code == 201
    errand = created.json()["errand"]
    assert errand["status"] == "assigned" and errand["title"] == "找烤串店" and errand["events"] == []
    # The same request again is the same step.
    again = start(client, person)
    assert again.status_code == 200 and again.json()["errand"]["id"] == errand["id"]
    [row] = steps_in_inbox(client, cloud)
    assert row["card"] == errand["id"] and row["prompt_hint"] == "" and "烤串" not in row["speak"]
    claimed = client.post(f"/app/v1/executor/steps/{errand['id']}/start", headers=cloud)
    assert claimed.status_code == 200
    step = claimed.json()["step"]
    assert set(step) == {"id", "goal", "title", "brief", "limit_s", "remaining_s", "frame"}
    assert step["goal"] == "在美团外卖上找评分高的烤串店，比较三家" and step["title"] == "找烤串店"
    assert step["brief"] == errands.BRIEF and step["limit_s"] == CONFIG.errand_step_limit_s
    assert 0 < step["remaining_s"] <= CONFIG.errand_step_limit_s
    payload = json.dumps(step, ensure_ascii=False)
    assert patient not in payload and "王阿姨" not in payload
    # A repeated claim (a reply lost on the way) gets the same step; the step is running.
    repeated = client.post(f"/app/v1/executor/steps/{errand['id']}/start", headers=cloud).json()["step"]
    assert {key: value for key, value in repeated.items() if key != "remaining_s"} == \
        {key: value for key, value in step.items() if key != "remaining_s"}
    events = client.post(f"/app/v1/executor/steps/{errand['id']}/events", headers=cloud, json={"events": [
        {"title": "打开浏览器"}, {"title": "打开浏览器"}, {"title": "搜索 烤串\n店"}, {"title": ""}, {"title": "长" * 200}]})
    assert events.json()["cancel"] is False
    read = client.get(f"/app/v1/errands/{errand['id']}?after=0", headers=person).json()["errand"]
    assert read["status"] == "running"
    assert [event["title"] for event in read["events"]] == ["打开浏览器", "搜索 烤串 店", "长" * errands.EVENT_TITLE_MAX]
    assert client.get(f"/app/v1/errands/{errand['id']}?after=2", headers=person).json()["errand"]["events"][0]["seq"] == 3
    handover = {"summary": "评分最高的是老王烤串", "extra": "dropped", "found": [
        {"title": "老王烤串", "detail": "4.9 分，人均 60", "link": "imeituan://www.meituan.com/shop?id=1"},
        {"title": "小李串店", "link": "javascript:alert(1)"}, "阿强烧烤", {"detail": "no title"}],
        "continue": {"app": "美团外卖", "link": "file:///sdcard/x", "path": "美团外卖 › 搜索「老王烤串」"}}
    finished = client.post(f"/app/v1/executor/steps/{errand['id']}/finish", headers=cloud, json={
        "status": "completed", "result": "找到了三家。", "handover": handover})
    assert finished.json()["ok"] is True
    done = client.get(f"/app/v1/errands/{errand['id']}", headers=person).json()["errand"]
    assert done["status"] == "completed" and done["result"] == "找到了三家。"
    assert done["handover"] == {"summary": "评分最高的是老王烤串", "found": [
        {"title": "老王烤串", "detail": "4.9 分，人均 60", "link": "imeituan://www.meituan.com/shop?id=1"},
        {"title": "小李串店"}, {"title": "阿强烧烤"}], "continue": {"app": "美团外卖", "path": "美团外卖 › 搜索「老王烤串」"}}
    assert "executor" not in done and account not in json.dumps(done)
    assert db.connect().execute("SELECT errand FROM executors WHERE patient=?", (account,)).fetchone()[0] is None
    # The person's inbox never carries a step: installed apps reject kinds they do not know.
    assert all(row["kind"] != "errand_step" for row in
               client.get("/app/v1/inbox?since=0&wait=0", headers=person).json()["messages"])


def test_one_step_per_executor_and_a_queue_position_when_busy(client):
    first, _ = enroll(client)
    second, _ = enroll(client)
    cloud, _ = executor(client)
    online(client, cloud)
    one = start(client, first, "req-cloud-one1").json()["errand"]
    two = start(client, second, "req-cloud-two2").json()["errand"]
    assert one["status"] == "assigned"
    assert two["status"] == "queued" and two["queue_position"] == 1
    assert [row["card"] for row in steps_in_inbox(client, cloud)] == [one["id"]]
    client.post(f"/app/v1/executor/steps/{one['id']}/start", headers=cloud)
    client.post(f"/app/v1/executor/steps/{one['id']}/finish", headers=cloud, json={"status": "failed", "result": "页面打不开"})
    failed = client.get(f"/app/v1/errands/{one['id']}", headers=first).json()["errand"]
    assert failed["status"] == "failed" and failed["reason"] == "executor_failed"
    assert client.get(f"/app/v1/errands/{two['id']}", headers=second).json()["errand"]["status"] == "assigned"
    assert [row["card"] for row in steps_in_inbox(client, cloud)] == [one["id"], two["id"]]


def test_a_step_that_fell_short_but_found_something_is_partial(client):
    person, _ = enroll(client)
    cloud, _ = executor(client)
    online(client, cloud)
    errand = start(client, person).json()["errand"]
    client.post(f"/app/v1/executor/steps/{errand['id']}/start", headers=cloud)
    client.post(f"/app/v1/executor/steps/{errand['id']}/finish", headers=cloud, json={
        "status": "failed", "result": "价格要登录才显示。",
        "handover": {"summary": "价格要登录", "found": [{"title": "信必可都保 160μg", "link": "https://item.m.jd.com/product/1.html"}]}})
    done = client.get(f"/app/v1/errands/{errand['id']}", headers=person).json()["errand"]
    assert done["status"] == "partial" and "reason" not in done
    assert done["handover"]["found"] == [{"title": "信必可都保 160μg", "link": "https://item.m.jd.com/product/1.html"}]


def test_the_step_limit_ends_a_step_and_releases_the_executor_later(client, wall):
    person, _ = enroll(client)
    cloud, account = executor(client)
    online(client, cloud)
    errand = start(client, person).json()["errand"]["id"]
    client.post(f"/app/v1/executor/steps/{errand}/start", headers=cloud)
    wall[0] += CONFIG.errand_step_limit_s + 1
    errands.sweep()
    read = client.get(f"/app/v1/errands/{errand}", headers=person).json()["errand"]
    assert read["status"] == "failed" and read["reason"] == "time_limit"
    assert client.get(f"/app/v1/executor/steps/{errand}/control?watching=0&wait=0", headers=cloud).json()["cancel"] is True
    # Until it reports back (or the grace passes) the executor keeps the step: nothing else starts on that phone.
    assert db.connect().execute("SELECT errand FROM executors WHERE patient=?", (account,)).fetchone()[0] == errand
    wall[0] += errands.RELEASE_GRACE_S + 1
    online(client, cloud)
    errands.sweep()
    assert db.connect().execute("SELECT errand FROM executors WHERE patient=?", (account,)).fetchone()[0] is None
    # A late report does not change the ended step.
    client.post(f"/app/v1/executor/steps/{errand}/finish", headers=cloud, json={"status": "completed", "result": "晚了"})
    assert client.get(f"/app/v1/errands/{errand}", headers=person).json()["errand"]["status"] == "failed"


def test_an_unclaimed_step_fails_and_an_offline_pool_is_refused(client, wall):
    person, _ = enroll(client)
    assert start(client, person).json()["error"]["reason"] == "no_executor"
    cloud, account = executor(client)
    assert start(client, person, "req-cloud-off1").json()["error"] == {
        "code": "cloud_unavailable", "message": "云手机现在用不了", "reason": "executor_offline"}
    online(client, cloud)
    errand = start(client, person, "req-cloud-on01").json()["errand"]["id"]
    wall[0] += errands.CLAIM_S + 1
    errands.sweep()
    read = client.get(f"/app/v1/errands/{errand}", headers=person).json()["errand"]
    assert read["status"] == "failed" and read["reason"] == "executor_lost"
    assert client.post(f"/app/v1/executor/steps/{errand}/start", headers=cloud).status_code == 409


def test_stop_ends_the_step_for_the_person_and_tells_the_executor(client):
    person, _ = enroll(client)
    cloud, account = executor(client)
    online(client, cloud)
    queued_person, _ = enroll(client)
    errand = start(client, person).json()["errand"]["id"]
    queued = start(client, queued_person, "req-cloud-queue").json()["errand"]["id"]
    assert client.post(f"/app/v1/errands/{queued}/stop", headers=queued_person).json()["errand"]["status"] == "cancelled"
    client.post(f"/app/v1/executor/steps/{errand}/start", headers=cloud)
    stopped = client.post(f"/app/v1/errands/{errand}/stop", headers=person).json()["errand"]
    assert stopped["status"] == "cancelled" and stopped["reason"] == "stopped"
    control = client.get(f"/app/v1/executor/steps/{errand}/control?watching=0&wait=5", headers=cloud).json()
    assert control["cancel"] is True and control["watch"] is False
    client.post(f"/app/v1/executor/steps/{errand}/finish", headers=cloud, json={"status": "cancelled"})
    read = client.get(f"/app/v1/errands/{errand}", headers=person).json()["errand"]
    assert read["status"] == "cancelled" and read["reason"] == "stopped"
    assert db.connect().execute("SELECT errand FROM executors WHERE patient=?", (account,)).fetchone()[0] is None


def test_frames_flow_only_while_someone_watches(client, wall):
    person, _ = enroll(client)
    cloud, _ = executor(client)
    online(client, cloud)
    errand = start(client, person).json()["errand"]["id"]
    client.post(f"/app/v1/executor/steps/{errand}/start", headers=cloud)
    frame = f"/app/v1/executor/steps/{errand}/frame"
    jpeg = {**cloud, "Content-Type": "image/jpeg"}
    first = client.post(frame, headers=jpeg, content=JPEG).json()
    assert {key: first[key] for key in ("cancel", "watch", "accepted")} == {"cancel": False, "watch": False, "accepted": False}
    assert client.get(f"/app/v1/errands/{errand}/frame?after=0&wait=0", headers=person).status_code == 204
    assert client.post(f"/app/v1/errands/{errand}/watch", headers=person, json={"watching": True}).json()["watching"] is True
    # The executor's control long-poll returns at once when watching starts.
    assert client.get(f"/app/v1/executor/steps/{errand}/control?watching=0&wait=20", headers=cloud).json()["watch"] is True
    assert client.post(frame, headers={**cloud, "Content-Type": "image/png"}, content=JPEG).status_code == 415
    assert client.post(frame, headers=jpeg, content=b"not a jpeg").json()["accepted"] is False
    assert client.post(frame, headers=jpeg, content=b"\xff\xd8\xff" + b"\x00" * errands.FRAME_MAX_BYTES).status_code == 413
    assert client.post(frame, headers=jpeg, content=JPEG).json()["accepted"] is True
    got = client.get(f"/app/v1/errands/{errand}/frame?after=0&wait=0", headers=person)
    assert got.status_code == 200 and got.content == JPEG and got.headers["x-frame-seq"] == "1"
    assert got.headers["content-type"] == "image/jpeg" and got.headers["cache-control"] == "no-store"
    assert client.get(f"/app/v1/errands/{errand}/frame?after=1&wait=0", headers=person).status_code == 204
    assert client.get(f"/app/v1/errands/{errand}", headers=person).json()["errand"]["frame_seq"] == 1
    # The heartbeat lapses (the chat was closed): frames stop.
    wall[0] += errands.WATCH_S + 1
    assert client.post(frame, headers=jpeg, content=JPEG).json()["accepted"] is False
    client.post(f"/app/v1/errands/{errand}/watch", headers=person, json={"watching": True})
    assert client.post(frame, headers=jpeg, content=JPEG).json()["accepted"] is True
    client.post(f"/app/v1/errands/{errand}/watch", headers=person, json={"watching": False})
    assert client.post(frame, headers=jpeg, content=JPEG).json()["accepted"] is False
    # An ended step keeps no frame.
    client.post(f"/app/v1/executor/steps/{errand}/finish", headers=cloud, json={"status": "completed"})
    assert client.get(f"/app/v1/errands/{errand}/frame?after=0&wait=0", headers=person).status_code == 204
    assert client.post(f"/app/v1/errands/{errand}/watch", headers=person, json={"watching": True}).json()["watching"] is False


def test_long_poll_returns_on_new_steps_and_validates_input(client):
    person, _ = enroll(client)
    cloud, _ = executor(client)
    online(client, cloud)
    assert start(client, person, "bad id!").status_code == 400
    assert start(client, person, goal="  ").status_code == 400
    assert start(client, person, goal="长" * (errands.GOAL_MAX + 1)).status_code == 400
    errand = start(client, person, title="").json()["errand"]
    assert errand["title"] == "在美团外卖上找评分高的烤串店，比较三家"[:16]
    began = time.monotonic()
    assert client.get(f"/app/v1/errands/{errand['id']}?status=assigned&wait=1", headers=person).json()["errand"]["status"] == "assigned"
    assert time.monotonic() - began >= 0.9
    # A status the app has not seen yet returns at once.
    began = time.monotonic()
    client.get(f"/app/v1/errands/{errand['id']}?status=queued&wait=20", headers=person)
    assert time.monotonic() - began < 5
    for query in ("wait=21", "after=-1", "wait=x"):
        assert client.get(f"/app/v1/errands/{errand['id']}?{query}", headers=person).status_code == 400
    assert client.post(f"/app/v1/executor/steps/{errand['id']}/events", headers=cloud,
                       json={"events": [{"title": "x"}] * 21}).status_code == 400
    assert client.post(f"/app/v1/executor/steps/{errand['id']}/finish", headers=cloud, json={"status": "done"}).status_code == 400


def test_a_person_has_a_bounded_number_of_steps_and_the_queue_is_bounded(client):
    cloud, _ = executor(client)
    online(client, cloud)
    person, _ = enroll(client)
    replies = [start(client, person, f"req-cloud-many{n}").status_code for n in range(errands.PERSON_ACTIVE_MAX + 1)]
    assert replies == [201] * errands.PERSON_ACTIVE_MAX + [429]
    others = [enroll(client)[0] for _ in range(errands.QUEUE_MAX)]
    codes = [start(client, other, "req-cloud-other").json() for other in others]
    assert codes[-1]["error"]["reason"] == "cloud_busy"


def test_operator_command_creates_lists_and_removes_executors(client, capsys):
    person, _ = enroll(client)
    assert errands.cli(["create", "--label", "云手机二号"]) == 0
    printed = capsys.readouterr().out
    account = printed.split()[2]
    code = printed.split("recovery code ")[1].split()[0]
    headers = device()
    assert client.post("/app/v1/recover", headers=headers, json={"recovery_code": code}).json()["patient_id"] == account
    online(client, headers)
    assert errands.cli(["list"]) == 0
    listed = capsys.readouterr().out
    assert account in listed and "云手机二号" in listed and "seen 0 s ago" in listed
    errand = start(client, person).json()["errand"]["id"]
    assert errands.cli(["remove", account]) == 0
    assert client.get(f"/app/v1/errands/{errand}", headers=person).json()["errand"]["reason"] == "executor_removed"
    assert errands.cli(["remove", account]) == 1
    assert "executor" not in client.get(BOOT, headers={**headers, **NEW_BUILD}).json()


def test_operator_command_never_creates_a_database(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(CONFIG, "home", tmp_path / "missing")
    assert errands.cli(["list"]) == 2
    assert errands.cli(["create"]) == 2
    assert not (tmp_path / "missing").exists()
    assert "service environment" in capsys.readouterr().err


def test_deleting_a_person_deletes_their_steps(client):
    person, patient = enroll(client)
    cloud, account = executor(client)
    online(client, cloud)
    errand = start(client, person).json()["errand"]["id"]
    client.post(f"/app/v1/executor/steps/{errand}/start", headers=cloud)
    client.post(f"/app/v1/executor/steps/{errand}/events", headers=cloud, json={"events": [{"title": "打开浏览器"}]})
    from superline import purge
    with db.tx() as conn:
        purge.purge(conn, patient)
    conn = db.connect()
    assert conn.execute("SELECT count(*) FROM errands WHERE patient=?", (patient,)).fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM errand_events WHERE errand=?", (errand,)).fetchone()[0] == 0
    # The executor learns the step is gone and is released by the sweep.
    assert client.get(f"/app/v1/executor/steps/{errand}/control?wait=0", headers=cloud).status_code == 404
    errands.sweep()
    assert conn.execute("SELECT errand FROM executors WHERE patient=?", (account,)).fetchone()[0] is None
