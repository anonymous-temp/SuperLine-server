"""Disease and reminder workflows through the public installation API."""
import json
from urllib.parse import urlsplit

from superline import clock, wm
from superline.integrations import frontier
from tests.s1_support import call, client, rpc, s1_home
from tests.test_public_launch import _catalogue, _enroll

CARE_TOOLS = {"checkin", "scale_due", "scale_submit"}
CARE_FIELDS = {"pads", "psa", "testosterone", "next_injection"}


def _page(client, headers, page):
    link = urlsplit(client.get("/app/v1/page-link", params={"page": page}, headers=headers).json()["url"])
    assert client.get(f"{link.path}?{link.query}").is_success


def _condition(client, headers, spec_id, **fields):
    return call(client, "condition_record", {"spec_id": spec_id, **fields}, headers=headers)


def _lab(client, headers, point, value, day):
    return call(client, "ledger_add", {"point": point, "value": value, "observed_at": day,
                                       "request_id": f"result-{day}-{point}"}, headers=headers)


def test_public_condition_uses_treatment_start_and_own_ledger(client, wall_clock):
    wall_clock.set("2026-11-28T08:00:00+08:00")
    lung, _ = _enroll(client)
    prostate, _ = _enroll(client)
    other, _ = _enroll(client)
    tools = rpc(client, "tools/list", headers=lung).json()["result"]["tools"]
    spec_field = next(tool for tool in tools if tool["name"] == "condition_record")["inputSchema"]["properties"]["spec_id"]
    assert set(spec_field["enum"]) == {"other", *(spec.id for spec in wm.specs.specs())}
    assert not CARE_TOOLS & _catalogue(client, lung)
    assert not CARE_FIELDS & client.get("/app/v1/snapshot", headers=lung).json().keys()
    assert call(client, "peers_compare", headers=lung)["data"]["reason"] == "condition"
    condition = _condition(client, lung, "nsclc_egfr_tki", regimen="奥希替尼", request_id="condition-lung")
    assert condition["ok"]

    incomplete = call(client, "forecast", headers=lung)
    assert incomplete["data"]["reason"] == "missing_input"
    assert "当前治疗的开始日期" in incomplete["say"] and "CEA" in incomplete["say"]
    for day, value in (("2026-10-28", 4.6), ("2026-11-24", 7.9)):
        assert _lab(client, lung, "x_cea", value, day)["ok"]

    started = dict(started_on="2026-04-04", request_id="condition-start")
    assert _condition(client, lung, "nsclc_egfr_tki", **started)["data"]["regimen"] == "奥希替尼"
    assert _condition(client, lung, "nsclc_egfr_tki", **started)["duplicate"]
    outcome = rpc(client, "tools/call", {"name": "forecast", "arguments": {"weeks": 52}}, headers=lung).json()["result"]
    data = outcome["structuredContent"]["data"]
    assert data["estimate"] is True
    assert "estimate" not in outcome["content"][0]["text"]
    assert data["start"]["week"] == 34 and data["start"]["value"] == 7.9
    assert data["goal"]["headline"]["value"] is not None
    assert {fork["zh"] for fork in data["disease"]["forks"]} == {"常漏服", "8 周复查"}
    peers = call(client, "peers_compare", headers=lung)["data"]
    assert peers["disease"] == "nsclc_egfr_tki" and peers["position"]["percentile"] is not None
    assert call(client, "status_read", headers=lung)["data"]["state_est"]["weeks_on"] == 34.0
    assert call(client, "checkin", {"pads": 1}, headers=lung)["error"]["code"] == "feature_unavailable"
    _page(client, lung, "trajectory")
    data = client.get("/m/api/trajectory").json()
    assert [row["value"] for row in data["history"]] == [4.6, 7.9]
    assert data["peers"]["position"]["percentile"] is not None
    rows = [json.loads(line) for line in client.get("/m/api/forecast?weeks=52&n=10").text.splitlines()]
    assert next(row for row in rows if row["type"] == "summary")["goal"]["headline"]["value"] is not None

    assert _condition(client, prostate, "prostate_post_rp", request_id="condition-prostate")["ok"]
    assert CARE_TOOLS <= _catalogue(client, prostate)
    boot = client.get("/app/v1/bootstrap", headers=prostate).json()
    assert "continence-followup" in {skill["name"] for skill in boot["medical_layer"]["skills"]}
    lung_boot = client.get("/app/v1/bootstrap", headers=lung).json()
    assert "continence-followup" not in {skill["name"] for skill in lung_boot["medical_layer"]["skills"]}
    assert call(client, "checkin", {"pads": 2, "request_id": "prostate-checkin"}, headers=prostate)["ok"]
    assert call(client, "forecast", headers=prostate)["data"]["goal"]["headline"] is not None

    assert _condition(client, other, "other", condition_name="Other condition", request_id="condition-other")["ok"]
    for day, value in (("2026-11-12", 5.7), ("2026-11-25", 6.1)):
        assert _lab(client, other, "x_glucose", value, day)["ok"]
    for tool in ("forecast", "peers_compare", "status_read"):
        result = call(client, tool, headers=other)
        assert "目前不支持这个病种" in result["say"]
    _page(client, other, "trajectory")
    data = client.get("/m/api/trajectory?include_peers=0").json()
    assert data["disease"] is None
    assert any(series["point"] == "x_glucose" and [r["value"] for r in series["history"]] == [5.7, 6.1]
               for series in data["lab_trends"])
    assert all(series["point"] != "x_cea" for series in data["lab_trends"])


def test_upcoming_reminders_returns_only_this_installation_and_horizon(client, wall_clock):
    headers, _ = _enroll(client)
    other, _ = _enroll(client)
    direct = call(client, "reminder_set", {"in_minutes": 30, "text": "取报告", "request_id": "local-alarm"}, headers=headers)
    appointment = call(client, "appointment_record", {"date": "2026-11-19", "time": "10:30", "place": "市中心医院",
                       "purpose": "复诊", "request_id": "local-appointment"}, headers=headers)
    assert call(client, "reminder_set", {"at": "2026-11-25T08:00:01+08:00", "text": "晚一周",
                                        "request_id": "later-alarm"}, headers=headers)["ok"]
    path = "/app/v1/reminders/upcoming"
    assert client.get(path).status_code == 401
    assert client.get(path, headers=other).json()["reminders"] == []
    response = client.get(path, headers=headers)
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["reminders"] == [
        {"id": direct["data"]["id"], "due_at": "2026-11-18T08:30:00+08:00", "title": "提醒", "body": "取报告"},
        {"id": appointment["data"]["reminder_id"], "due_at": "2026-11-19T09:30:00+08:00",
         "title": "预约提醒", "body": "2026-11-19 10:30 · 市中心医院 · 复诊"},
    ]
    wall_clock.set("2026-11-19T08:00:00+08:00")
    ids = [row["id"] for row in client.get(path, headers=headers).json()["reminders"]]
    assert appointment["data"]["reminder_id"] in ids and direct["data"]["id"] not in ids


def test_foryou_waits_for_account_context(client, monkeypatch):
    headers, patient = _enroll(client)
    client.portal.call(frontier.poll_once, True)
    assert frontier.stored_items()
    _page(client, headers, "foryou")
    body = client.get("/m/api/foryou").json()
    assert body["news"] == body["trials"] == []
    assert "告诉 SuperLine" in body["news_empty"]
    assert client.portal.call(frontier.push_cycle, patient) == []

    assert _condition(client, headers, "nsclc_egfr_tki", regimen="奥希替尼", started_on="2026-04-04",
                      request_id="news-condition")["ok"]
    assert _lab(client, headers, "x_cea", 7.9, "2026-11-14")["ok"]
    frontier.upsert_items([
        {"item_id": "fr:osimertinib", "title": "奥希替尼随访研究", "published_at": clock.real.iso(),
         "summary": "随访研究报告了治疗后复查情况。", "url": "https://example.test/study"},
        {"item_id": "fr:marathon", "title": "健康宣传马拉松", "published_at": clock.real.iso(),
         "summary": "当地本周举行活动。", "url": "https://example.test/event"},
    ])

    class Memory:
        async def recall(self, subject, query, limit):
            return [{"text": "想了解奥希替尼治疗期间的复查"}] if subject == patient else []

    from tests.c2_frontier_test_support import deepseek_transport

    checks = []
    check = frontier.llm_check

    async def observe(item, context, interests):
        checks.append((context, interests))
        return await check(item, context, interests)

    monkeypatch.setattr(frontier, "_llm_transport", deepseek_transport(
        rewrite_replies=["这项研究观察奥希替尼治疗后的复查。研究记录了随访结果。报道列出了研究来源。"],
        yes=lambda title: "奥希替尼随访研究" in title,
    ))
    monkeypatch.setattr(frontier, "_interest_cache", {})
    monkeypatch.setattr(frontier, "llm_check", observe)
    monkeypatch.setattr("superline.integrations.get_memory", Memory)
    body = client.get("/m/api/foryou").json()
    assert [row["item_id"] for row in body["news"]] == ["fr:osimertinib"]
    assert body["news_empty"] is None
    pushed = client.portal.call(frontier.push_cycle, patient)
    assert [row["item_id"] for row in pushed] == ["fr:osimertinib"]
    assert checks and all(context["regimen"] == "奥希替尼" and any(fact["value"] == 7.9 for fact in context["facts"])
                          and interests == ["想了解奥希替尼治疗期间的复查"] for context, interests in checks)


def test_prescreen_requires_recorded_condition_and_scopes_local_catalogue(client):
    diabetes, _ = _enroll(client)
    lung, _ = _enroll(client)
    assert _lab(client, diabetes, "x_cyfra211", 3.2, "2026-11-16")["ok"]
    missing = call(client, "trial_prescreen", headers=diabetes)
    assert missing["data"]["reason"] == "condition_required" and missing["data"]["trials"] == []
    assert _condition(client, diabetes, "other", condition_name="2型糖尿病", request_id="condition-diabetes")["ok"]
    response = call(client, "trial_prescreen", headers=diabetes)["data"]
    assert response["reason"] == "no_catalogue_trials"
    assert response["trials"] == [] and response["matching_total"] == 0 and response["registry_search_url"]
    assert _condition(client, lung, "nsclc_egfr_tki", request_id="condition-lung")["ok"]
    result = call(client, "trial_prescreen", headers=lung)["data"]
    assert result["trials"]
    ids = {trial["trial_id"] for trial in result["trials"]}

    # Registry labels in another language resolve to the same exact scope.
    assert _condition(client, lung, "other", condition_name="非小细胞肺癌", request_id="condition-free-text")["ok"]
    listed = call(client, "trial_prescreen", headers=lung)["data"]["trials"]
    assert {trial["trial_id"] for trial in listed} == ids


def test_non_spec_trajectory_plots_dated_hba1c_and_vitals(client, wall_clock):
    wall_clock.set("2026-11-29T08:00:00+08:00")
    headers, _ = _enroll(client)
    assert _condition(client, headers, "other", condition_name="2型糖尿病", request_id="condition-trend")["ok"]
    assert _lab(client, headers, "HbA1c", 7.9, "2026-11-12")["ok"]
    assert _lab(client, headers, "HbA1c", 7.4, "2026-11-25")["ok"]
    for day, weight in (("2026-11-12", 62.5), ("2026-11-25", 62.1)):
        assert call(client, "ledger_add", {"point": "体重", "value": weight, "unit": "kg",
                                           "observed_at": day, "request_id": f"weight-{day}"}, headers=headers)["ok"]
    _page(client, headers, "trajectory")
    data = client.get("/m/api/trajectory?include_peers=0").json()
    assert data["ok"] and data["disease"] is None
    trends = {entry["point"]: [fact["value"] for fact in entry["history"]] for entry in data["lab_trends"]}
    assert trends == {"x_hba1c": [7.9, 7.4], "point_47": [62.5, 62.1]}


def test_foryou_reports_a_search_timeout_with_or_without_partial_results(client, monkeypatch):
    headers, patient = _enroll(client)
    _page(client, headers, "foryou")
    assert _condition(client, headers, "nsclc_egfr_tki", request_id="timeout-condition")["ok"]

    async def timed_out(subject, query):
        assert subject == patient and query is None
        return [], True

    monkeypatch.setattr(frontier, "search_for", timed_out)
    for news in ([], [{"item_id": "fr:partial"}]):
        monkeypatch.setattr(frontier, "foryou_view", lambda *args, **kwargs: news)
        response = client.get("/m/api/foryou").json()
        assert response["news"] == news and response["news_timed_out"] is True
