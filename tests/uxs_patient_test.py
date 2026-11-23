import pytest

from superline import pages
from superline.integrations import frontier, memory
from superline.integrations.trials_v2 import view
from superline.medical.persona import PERSONA
from tests.s1_support import DEVICE, call, client, confirm, s1_home


def test_patient_pages_use_mika_tokens_and_shared_retry():
    for name in ('memory', 'trajectory', 'foryou'):
        page = (pages.ASSETS / f'{name}.html').read_text()
        assert '<h1' not in page and 'page-head' not in page
        assert 'bottom-nav' in page
        assert 'progress-dots' in page
    css = (pages.ASSETS / 'pages.css').read_text()
    for token in ('--t-body: 15.5px', '--t-title: 17px', '--row-min: 52px', '--page: 16px',
                  '--radius-card: 16px', '--radius-dialog: 26px', '#f7f7f8', '#0e0e10'):
        assert token in css
    shared = (pages.ASSETS / 'api.js').read_text()
    assert '这页没打开' in shared and '再试一次' in shared and 'addEventListener' in shared


def test_patient_assets_and_greeting_use_plain_copy():
    for path in pages.ASSETS.iterdir():
        if path.suffix in ('.html', '.js'):
            for word in ('您', '模拟', '云端', '本机', '同步', '回执', '复验', '推演', '待判定'):
                assert word not in path.read_text(), (path.name, word)
    assert '周叔' in PERSONA and '100 字' in PERSONA and '临江医院' in PERSONA


def test_memory_cleaning_and_one_off_turn_filter():
    old = '用户有早上起床练盆底肌的习惯；2026-11-23 要求定明早闹钟；患者喜欢散步。'
    assert memory.memory_sentences(old, distilled=True) == ['早上起床练盆底肌', '喜欢散步']
    assert memory.memory_sentences('抽血预约时间偏好早上 7 点半（2026-11-23 提出约下周二抽血）') == ['抽血偏好早上 7 点半']
    texts = ['帮我定个明早 6:50 的闹钟', '明天帮我约抽血', '帮我设个提醒', '记住，以后复诊都约周四上午']
    turn = [{'role': 'user', 'text': s} for s in texts]
    turn.append({'role': 'user', 'text': '帮我看一下天气', 'action': 'delegated'})
    assert [m['text'] for m in memory.patient_messages(turn)] == texts[-1:]


def test_foryou_relevance_excludes_advanced_disease_and_statistical_copy():
    profile = {'phase': '根治术后', 'stage': 'III', 'surgery': True, 'continence': True,
               'drugs': ['triptorelin'], 'classes': ['gnrh_agonist']}
    assert frontier.patient_topic_matches('前列腺癌术后盆底训练', profile)
    assert frontier.patient_topic_matches('前列腺癌术后 PSA 复查', profile)
    assert not frontier.patient_topic_matches('转移性去势抵抗性前列腺癌', profile)
    assert not frontier.patient_topic_matches('非转移性去势抵抗性前列腺癌', profile)
    assert frontier.patient_topic_matches('非转移性前列腺癌术后控尿恢复', profile)
    assert frontier.patient_news_sentences('术后控尿有改善（HR 0.42，95% CI 0.2–0.7）。另一组也有改善。') == [
        '术后控尿有改善。', '另一组也有改善。']


@pytest.mark.parametrize('recruiting', ['进行中（不再招募）', '还没开始招人', None])
def test_nonrecruiting_trial_cannot_look_eligible(recruiting):
    assert view.patient_fit('possible', recruiting) == 'unknown'
    assert not view.recruiting_now(recruiting)
    assert view.patient_fit('ineligible', recruiting) == 'ineligible'


def test_foryou_default_limits_relevance_and_more(client):
    from superline.integrations import trials_v2

    titles = ["盆底肌训练", "尿垫记录", "复查 PSA", "术后控尿"]
    for n, topic in enumerate(titles):
        trials_v2.catalogue().upsert([{"trial_id": f"NCT9000000{n}", "title_zh": f"前列腺癌术后{topic}研究",
                                      "recruiting": "RECRUITING", "relevance_tier": "A"}])
    trials_v2.catalogue().upsert([
        {"trial_id": "NCT90000004", "title_zh": "前列腺癌术后控尿复查", "recruiting": "ACTIVE_NOT_RECRUITING",
         "relevance_tier": "A"},
        {"trial_id": "NCT90000005", "title_zh": "转移性去势抵抗性前列腺癌术后复查",
         "recruiting": "RECRUITING", "relevance_tier": "A"},
    ])
    frontier.upsert_items([{
        "item_id": f"fr:uxs{n}", "title": f"前列腺癌术后{topic}", "published_at": "2026-11-16T10:00:00+08:00",
        "source": "期刊", "url": f"https://example.org/uxs{n}", "topics": [],
        "summary": "术后用垫数少了（HR 0.42，95% CI 0.2–0.7）。这项研究也跟踪了恢复时间。",
    } for n, topic in enumerate(titles + [titles[0], "转移性去势抵抗性随访"])])
    page_session(client, "foryou")
    initial = client.get("/m/api/foryou").json()
    assert initial["ok"]
    assert len(initial["news"]) == len(initial["trials"]) == 3
    all_news = client.get("/m/api/foryou?all=news").json()
    all_trials = client.get("/m/api/foryou?all=trials").json()
    assert len(all_news["news"]) == initial["news_more"] + 3
    assert len(all_trials["trials"]) == initial["trials_more"] + 3
    assert len([item for item in all_news["news"] if item["item_id"].startswith("fr:uxs")]) == 4
    assert all("HR" not in item["one_line"] and "CI" not in item["one_line"] for item in all_news["news"])
    shown = {item["trial_id"] for item in all_trials["trials"]}
    assert {f"NCT9000000{n}" for n in range(4)} <= shown
    assert shown.isdisjoint({"NCT90000004", "NCT90000005"})
    detail = client.get("/m/api/foryou?trial_id=NCT90000004").json()["trial"]
    assert detail["fit"] != "可能符合" and detail["recruiting"] == "在进行，不再招人"


def page_session(client, page):
    from urllib.parse import urlsplit

    path = urlsplit(client.get("/app/v1/page-link", params={"page": page}, headers=DEVICE).json()["url"])
    assert client.get(f"{path.path}?{path.query}").is_success


def test_booking_updates_original_card_and_patient_receipts(client):
    from superline import db

    draft = call(client, "booking_propose", {"request_id": "uxs-booking-hold", "items": [
        {"service": "lab", "date": "2026-11-19", "time": "07:30"},
    ]})
    ref = draft["data"]["proposal_id"]
    card_id = draft["card"]
    initial = client.get(f"/app/v1/cards/{card_id}", headers=DEVICE).json()
    assert initial["title"] == "约抽血 · 等你点同意"
    token = confirm(client, ref).json()["confirm_token"]
    submitted = call(client, "booking_submit", {"request_id": "uxs-booking-done", "proposal_id": ref,
                                               "confirm_token": token})
    assert submitted["card"] == card_id
    updated = client.get(f"/app/v1/cards/{card_id}", headers=DEVICE).json()
    assert updated["title"] == "约好了 · 抽血"
    assert updated["data"]["status"] == "submitted" and updated["data"]["reminders"]
    assert not db.connect().execute("SELECT 1 FROM cards WHERE type='receipt'").fetchone()
    checkin = call(client, "checkin", {"request_id": "uxs-checkin", "pads": 2, "nocturia": 2})
    reminder = call(client, "reminder_set", {"request_id": "uxs-reminder", "in_minutes": 8, "text": "带就诊卡"})
    for result in (draft, submitted, checkin, reminder):
        assert result["ok"]
        assert all(word not in result["say"] for word in ("您", "模拟", "提交", "回执", "同步", "云端", "本机"))
    assert "2 片垫" in checkin["say"] and "夜里起了 2 次" in checkin["say"]
    assert reminder["say"] == "提醒设好了。"


def test_memory_splits_legacy_items_keeps_category_and_undoes_one_clause(client, monkeypatch, wall_clock):
    from time import monotonic, sleep
    from superline import ids
    from superline.integrations import base

    adapter = memory.FakeAdapter()
    monkeypatch.setattr(base, "get_memory", lambda: adapter)
    client.portal.call(adapter.remember, ids.ZHOU, "用户喜欢散步；患者爱喝温茶；2026-11-23 要求定明早闹钟",
                       "habit", None)
    wall_clock.set("2026-11-18T09:00:00+08:00")
    assert call(client, "mem_remember", {"request_id": "uxs-remember", "text": "患者爱听戏"})["ok"]
    page_session(client, "memory")

    def refreshed():
        data = client.get("/m/api/memory").json()
        deadline = monotonic() + 2
        while data["syncing"] and monotonic() < deadline:
            sleep(.01)
            data = client.get("/m/api/memory?poll=1").json()
        assert not data["syncing"]
        return data

    data = refreshed()
    assert data["items"][0]["text"] == "爱听戏"
    assert {item["text"] for item in data["items"]} == {"爱听戏", "喜欢散步", "爱喝温茶"}
    segmented = next(item["line_id"] for item in data["items"] if item["text"] == "喜欢散步")
    edited = client.post("/m/api/memory/edit", json={"line_id": segmented, "text": "用户喜欢傍晚散步"})
    assert edited.is_success
    assert "喜欢傍晚散步" in {item["text"] for item in refreshed()["items"]}
    gone = client.post("/m/api/memory/forget", json={"line_id": segmented}).json()["result"]
    assert gone["restorable"] and gone["line_id"] == segmented
    assert {item["text"] for item in refreshed()["items"]} == {"爱听戏", "爱喝温茶"}
    assert client.post("/m/api/memory/restore", json={"line_id": segmented}).is_success
    assert {item["text"] for item in refreshed()["items"]} == {"爱听戏", "爱喝温茶", "喜欢傍晚散步"}


def test_memory_switch_disables_remember_and_marked_turns(client):
    from superline import db

    page_session(client, "memory")
    assert client.post("/m/api/memory/use", json={"enabled": False}).json()["enabled"] is False
    assert client.get("/m/api/memory").json()["memory_enabled"] is False
    result = call(client, "mem_remember", {"request_id": "uxs-disabled", "text": "喜欢散步"})
    assert result["data"]["status"] == "disabled"

    def send(name, text, action=None):
        message = {"role": "user", "text": text, "ts": "2026-11-18T08:00:00+08:00"}
        if action:
            message["action"] = action
        reply = client.post("/app/v1/turns", headers=DEVICE, json={"request_id": name, "turn": [message]})
        assert reply.status_code == 202
        return db.connect().execute("SELECT status FROM memory_turn_queue WHERE request_id=?", (name,)).fetchone()[0]

    assert send("uxs-auto-disabled", "喜欢早上散步") == "skipped"
    assert client.post("/m/api/memory/use", json={"enabled": True}).json()["enabled"] is True
    assert send("uxs-auto-one-off", "帮我看看天气", "delegated") == "skipped"
    assert send("uxs-auto-explicit", "记住以后都约第一个号", "booking") != "skipped"


def test_newer_booking_preference_replaces_older_one_and_can_be_restored(client, wall_clock):
    page_session(client, "memory")
    assert call(client, "mem_remember", {"request_id": "uxs-older-preference", "text": "抽血偏好早上 7 点半"})["ok"]
    wall_clock.set("2026-11-18T09:00:00+08:00")
    assert call(client, "mem_remember", {"request_id": "uxs-newer-preference", "text": "抽血都约早上第一个号"})["ok"]
    current = client.get("/m/api/memory?poll=1").json()
    assert [item["text"] for item in current["items"]] == ["抽血都约早上第一个号"]
    prior = next(item for item in current["forgotten"] if item["text"] == "抽血偏好早上 7 点半")
    assert prior["restorable"]
    wall_clock.set("2026-11-18T10:00:00+08:00")
    restored = client.post("/m/api/memory/restore", json={"line_id": prior["line_id"]})
    assert restored.is_success
    assert [item["text"] for item in client.get("/m/api/memory?poll=1").json()["items"]] == ["抽血偏好早上 7 点半"]
