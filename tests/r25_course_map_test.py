"""R25: the course map (docs/design/course-map.md) — data rules, engine numbers, three accounts, actions and the page."""
import asyncio
import json
import re
import shutil
import subprocess
import time
from datetime import date, datetime, timedelta
from urllib.parse import urlsplit

import httpx
import numpy as np
import pytest

from superline import clock, course_map, db, ledger, population, seeds, wm
from superline.config import HOSPITAL_DIRECTORY, ROOT
from superline.tools import trials
from superline.wm import _service, _spec
from superline.wm._course import derive
from superline.wm._inputs import Fact
from tests.s1_support import OPERATOR, call, client, rpc, s1_home  # noqa: F401
from tests.test_public_launch import _enroll

FORBIDDEN = re.compile("|".join(["演" + "示", "测" + "试", "示" + "例", "样" + "例", "de" + "mo", "simul" + "at", "mo" + "ck"]),
                       re.I)
GUIDE = {"guideId": 7, "title": "指南甲", "formulator": "学会乙", "guideYear": "2025", "url": "https://guide.test/7",
         "blocks": [{"blockContent": "第一段内容。"}, {"blockContent": "第二段内容。"}]}


@pytest.fixture
def evidence(s1_home, monkeypatch):
    """The EviMed guideline search, faked at its HTTP transport; `calls` lists the queries that reached it."""
    from superline.tools import knowledge

    (s1_home / "test-credentials" / "evimed.key").write_text(
        json.dumps({"base_url": "https://evidence.test/api", "key": "evidence-key"}))
    calls = []

    def upstream(request):
        assert request.url.path.endswith("/guide-block")
        calls.append(json.loads(request.content)["query"])
        return httpx.Response(200, json={"code": 200, "data": {"total": 1, "guides": [GUIDE]}})

    monkeypatch.setattr(knowledge, "transport", httpx.MockTransport(upstream))
    return calls


def open_map(client, headers):
    client.cookies.clear()
    link = urlsplit(client.get("/app/v1/page-link", params={"page": "trajectory"}, headers=headers).json()["url"])
    assert client.get(f"{link.path}?{link.query}").is_success
    response = client.get("/m/api/course-map")
    assert response.status_code == 200, response.text
    data = response.json()
    assert not FORBIDDEN.search(json.dumps(data, ensure_ascii=False))
    return data


def course_tool(client, headers):
    result = rpc(client, "tools/call", {"name": "course_map", "arguments": {}}, headers).json()["result"]
    return result["structuredContent"], json.loads(result["content"][0]["text"])


def lung_account(client):
    headers, patient = _enroll(client)
    seeded = client.post(f"/admin/patients/{patient}/reseed", headers=OPERATOR, json={"seed": "lung-demo"})
    assert seeded.status_code == 200, seeded.text
    return headers, patient


def prostate_account(client):
    headers, patient = _enroll(client)
    assert call(client, "condition_record", {"spec_id": "prostate_post_rp", "request_id": "r25-prostate"},
                headers=headers)["ok"]
    assert call(client, "ledger_add", {"point": "point_182", "value": "前列腺癌根治术", "observed_at": "2026-09-02",
                                       "request_id": "r25-surgery"}, headers=headers)["ok"]
    assert call(client, "ledger_add", {"point": "x_tpsa", "value": 0.02, "unit": "ng/mL", "observed_at": "2026-11-01",
                                       "request_id": "r25-psa-1101"}, headers=headers)["ok"]
    for day, pads in (("2026-11-12", 3), ("2026-11-14", 3), ("2026-11-16", 2), ("2026-11-17", 2)):
        assert call(client, "checkin", {"pads": pads, "observed_at": day, "request_id": f"r25-pads-{day}"},
                    headers=headers)["ok"]
    return headers, patient


def engine_shares(patient, weeks, horizons, kind, scenario=None):
    """Recompute the goal share at each horizon from the engine's own sample paths."""
    now = clock.real.now()
    forecast = _service._prepare({"patient": patient, "weeks": weeks, "n": course_map.FORECAST_PATHS,
                                  "scenario": scenario}, now)
    _, hits = forecast.draw(forecast.n, forecast.generator())
    if kind == "keep":
        return [float(np.mean((hits < 0) | (hits > n))) for n in horizons]
    return [float(np.mean((hits >= 0) & (hits <= n))) for n in horizons]


# --- data rules ---------------------------------------------------------------------------------------------------

def test_every_course_item_cites_a_resolvable_source_and_fits_its_spec():
    for spec in wm.specs.specs():
        raw = spec.raw
        course = raw["course"]
        sources = {row["id"]: row for row in raw["sources"]}
        items = []
        for section in ("follow_up", "early_signals", "branches"):
            for item in course[section]:
                items.append(item)
                items.extend(item.get("checks", ()))
                items.extend(item.get("ask_doctor", ()))
        assert items == [item for _, item in _spec.course_items(raw)]
        for item in items:
            assert item["source"] in sources, (spec.id, item)
            entry = sources[item["source"]]
            assert entry["text"] and (entry["id"] == "direction" or entry["url"].startswith("https://"))
        horizons = course["horizons_weeks"]
        assert horizons == sorted(horizons) and 4 <= horizons[0] and horizons[-1] <= spec.horizon["max"]
        assert course["goal_zh"].format(weeks=12, value=50)
        for item in course["follow_up"]:
            weeks = item.get("every_weeks") or spec.actions[item["every_weeks_from_action"]]["default"]
            assert isinstance(weeks, int) and weeks > 0
            assert item["anchor_points"] and set(item["anchor_points"]) <= set(raw["identify"]["points"])
            if "every_weeks_from_action" in item:
                assert item["source"] == spec.actions[item["every_weeks_from_action"]]["source"]
        for item in course["early_signals"]:
            assert item["kind"] == "marker_threshold" and item["rule"] == "current_state"
            assert item["point"] == spec.model["marker_points"]["primary"] and spec.outcome["upper_normal"] > 0
            assert "{threshold}" in item["zh"]
        for item in course["branches"]:
            if "when_state" in item:
                assert spec.goal["kind"] == "keep" and item["when_state"] not in spec.goal["states"]
                assert item["when_state"] in {state["id"] for state in spec.states}
            else:
                assert item["when_goal_missed"] is True and spec.goal["kind"] == "reach"
            if "compare_fork" in item:
                assert item["compare_fork"] in {fork["zh"] for fork in spec.forks()}
            assert item["chance_zh"].format(weeks=12, value=50)


def test_a_course_item_without_a_known_source_is_refused(tmp_path):
    raw = json.loads(json.dumps(wm.specs.get("nsclc_egfr_tki").raw))
    raw["course"]["branches"][0]["ask_doctor"].append({"zh": "问题"})
    path = tmp_path / f"{raw['id']}.json"
    with pytest.raises(_spec.SpecError, match="course"):
        _spec._validate(raw, path)
    raw["course"]["branches"][0]["ask_doctor"][-1]["source"] = "nowhere"
    with pytest.raises(_spec.SpecError, match="course"):
        _spec._validate(raw, path)


def test_threshold_is_the_design_formula_and_the_engine_boundary():
    spec = wm.specs.get("nsclc_egfr_tki")
    rule, upper = spec.model["current_state"], spec.outcome["upper_normal"]
    progression = spec.state_index("progression")
    start = datetime(2026, 6, 1, 9, tzinfo=clock.TZ)

    def fact(n, value, weeks):
        when = start + timedelta(weeks=weeks)
        return Fact(n, "x_cea", value, when.isoformat(), when, when)

    for nadir in (0.5, 3.1, 6.0, 12.0):
        threshold = course_map.marker_threshold(spec, nadir)
        assert threshold == pytest.approx(max(upper, nadir * (1 + rule["rise_from_nadir"])))
        as_of = start + timedelta(weeks=9)
        for factor, rises in ((1.01, True), (0.99, False)):
            rows = [fact(1, 40.0, 0), fact(2, nadir, 4), fact(3, threshold * factor, 8)]
            inputs = derive(spec, rows, as_of, {})
            assert (inputs.probs[progression] > 0) is rises, (nadir, factor)


# --- three accounts -----------------------------------------------------------------------------------------------

def test_lung_map_numbers_come_from_the_ledger_and_the_engine(client, evidence, wall_clock):
    headers, patient = lung_account(client)
    data = open_map(client, headers)
    spec = wm.specs.get("nsclc_egfr_tki")
    now = clock.real.now()
    assert data["disease"]["id"] == spec.id and data["as_of"] == now.date().isoformat()

    cea = sorted((fact["observed_at"][:10], fact["value"]) for fact in
                 ledger.patient_facts(patient, "x_cea", now=now))
    panels = [row for row in data["behind"] if row["kind"] == "panel"]
    assert [row["date"] for row in panels] == sorted({day for day, _ in cea})
    assert [next(v["value"] for v in row["values"] if v["point"] == "x_cea") for row in panels] == [v for _, v in cea]
    assert any(row["kind"] == "event" for row in data["behind"])

    state = wm.state({"patient": patient}, now=now)
    current = data["now"]
    assert current["weeks_on"] == state["weeks_on"]
    assert current["marker"]["latest"] == {"date": cea[-1][0], "value": cea[-1][1]}
    assert current["marker"]["nadir"]["value"] == min(value for _, value in cea)
    assert current["state_share"] == {row["id"]: round(p, 4) for row, p in zip(spec.states, state["level_probs"])}
    assert current["conditional_on"] == course_map.CONDITIONAL_ON
    assert len(current["marker"]["curve"]["p50"]) == max(spec.raw["course"]["horizons_weeks"]) + 1

    horizons = spec.raw["course"]["horizons_weeks"]
    engine = wm.predict({"patient": patient, "weeks": max(horizons), "n": course_map.FORECAST_PATHS, "stream": False},
                        now=now)
    recomputed = engine_shares(patient, max(horizons), horizons, "keep")
    assert [row["weeks"] for row in current["goal"]] == horizons
    for row, n, share in zip(current["goal"], horizons, recomputed):
        assert row["still"] == row["p"] == round(engine["goal"]["p_by_week"][n], 4) == round(share, 4)
        assert row["text"] == f"{n} 周仍无进展的可能 {course_map.percent_text(row['p'], row['percent'])}"
    branch = data["branches"][0]
    assert branch["id"] == "progression"
    for chance, goal in zip(branch["chances"], current["goal"]):
        assert chance["p"] == pytest.approx(1 - goal["p"]) and chance["percent"] == 100 - goal["percent"]

    signal = data["early_signals"][0]
    nadir = min(value for _, value in cea)
    assert signal["threshold"] == pytest.approx(max(5.0, nadir * 1.3), abs=1e-3)
    assert signal["nadir"]["value"] == nadir and signal["latest"]["value"] == cea[-1][1]
    assert signal["above"] is (cea[-1][1] > signal["threshold"])
    assert signal["text"] == f"CEA 升到 {signal['threshold']:.1f} ng/mL 以上，就提前去复查"
    assert signal["source"]["id"] == "cea_rise" and signal["source"]["url"].startswith("https://")

    follow_up = next(row for row in data["next"] if row["kind"] == "follow_up")
    last = max(day for day, _ in cea)
    assert follow_up["basis"] == {"last": last, "weeks": 4, "text": follow_up["basis"]["text"]}
    assert follow_up["date"] == (date.fromisoformat(last) + timedelta(weeks=4)).isoformat()
    assert follow_up["days_left"] == (date.fromisoformat(follow_up["date"]) - now.date()).days
    assert data["next"] == sorted(data["next"], key=lambda row: (row["date"], row.get("time") or "", row["id"]))

    assert evidence == ["奥希替尼 耐药 后续治疗"]
    assert branch["guidelines"] == [{"title": "指南甲", "publisher": "学会乙", "date": "2025", "url": "https://guide.test/7",
                                     "excerpt": "第一段内容。", "query": "奥希替尼 耐药 后续治疗"}]
    _, _, fits = trials.prescreen_fits(patient)
    assert branch["trials"]["recruiting"] == len(fits)
    assert [row["trial_id"] for row in branch["trials"]["top"]] == [card["trial_id"] for card in fits[:3]]
    assert branch["ask_doctor"][0]["source"]["id"] == "cea_rise" and branch["missing"] == []
    assert data["missing"] == []

    # The guideline lookup is cached per disease and query for seven days.
    open_map(client, headers)
    assert len(evidence) == 1
    wall_clock.set((now + timedelta(days=8)).isoformat())
    open_map(client, headers)
    assert len(evidence) == 2


def test_tool_returns_the_map_and_the_model_reads_it_without_curves(client, evidence):
    headers, patient = lung_account(client)
    body, text = course_tool(client, headers)
    assert body["ok"] and body["as_of"] and body["data"]["disease"]["id"] == "nsclc_egfr_tki"
    first = body["data"]["next"][0]
    assert body["say"] == f"下一站：{first['title']}，{course_map.day_text(first['date'])}。"
    assert body["data"]["now"]["marker"]["curve"] and body["data"]["now"]["actions"]
    raw = json.dumps(text, ensure_ascii=False)
    for key in ('"curve"', '"history"', '"actions"', '"model"', '"estimate"', '"_hint"'):
        assert key not in raw
    assert text["data"]["now"]["goal"] == body["data"]["now"]["goal"]
    assert text["data"]["early_signals"][0]["threshold"] == body["data"]["early_signals"][0]["threshold"]


def test_prostate_map_uses_its_own_plan_and_the_engine_fork(client, evidence):
    headers, patient = prostate_account(client)
    data = open_map(client, headers)
    spec = wm.specs.get("prostate_post_rp")
    assert data["disease"]["id"] == spec.id and data["early_signals"] == []
    assert [row["kind"] for row in data["behind"]] == ["treatment", "panel"]
    assert data["behind"][1]["values"][0]["value"] == 0.02
    now = data["now"]
    assert now["weeks_on"] == pytest.approx((date(2026, 11, 18) - date(2026, 9, 2)).days / 7, abs=0.05)
    assert now["marker"]["latest"] == {"date": "2026-11-17", "value": 2} and "nadir" not in now["marker"]
    horizons = spec.raw["course"]["horizons_weeks"]
    shares = engine_shares(patient, max(horizons), horizons, "reach")
    assert [row["reached"] for row in now["goal"]] == [round(share, 4) for share in shares]
    branch = data["branches"][0]
    fork = next(fork for fork in spec.forks() if fork["zh"] == branch["with_fork"]["zh"])
    trained = engine_shares(patient, max(horizons), horizons, "reach", fork["scenario"])
    assert [row["p"] for row in branch["with_fork"]["goal"]] == [round(share, 4) for share in trained]
    assert [row["percent"] for row in branch["chances"]] == [100 - row["percent"] for row in now["goal"]]
    questionnaires = [row for row in data["next"] if row["kind"] == "questionnaire"]
    assert {row["id"] for row in questionnaires} == {f"scale:{scale}" for scale in spec.raw["care"]["scales"]}
    assert not [row for row in data["next"] if row["kind"] == "follow_up"]
    assert data["missing"] == [] and branch["missing"] == []


def test_a_map_without_a_condition_has_stations_behind_and_next_only(client, evidence):
    headers, patient = _enroll(client)
    for day, value in (("2026-11-05", 5.6), ("2026-11-12", 6.1)):
        assert call(client, "ledger_add", {"point": "x_glucose", "value": value, "unit": "mmol/L", "observed_at": day,
                                           "request_id": f"r25-glucose-{day}"}, headers=headers)["ok"]
    assert call(client, "appointment_record", {"date": "2026-11-25", "time": "09:30", "place": "市第一医院",
                                               "department": "内分泌科", "purpose": "复诊", "request_id": "r25-visit"},
                headers=headers)["ok"]
    assert call(client, "reminder_set", {"at": "2026-11-20T08:00:00+08:00", "text": "空腹抽血",
                                         "request_id": "r25-reminder"}, headers=headers)["ok"]
    data = open_map(client, headers)
    assert data["disease"] is None and data["now"] is None
    assert data["branches"] == [] and data["early_signals"] == []
    assert [row["date"] for row in data["behind"]] == ["2026-11-05", "2026-11-12"]
    assert [[value["value"] for value in row["values"]] for row in data["behind"]] == [[5.6], [6.1]]  # mirror shown once
    assert [(row["kind"], row["title"]) for row in data["next"]] == [("reminder", "空腹抽血"), ("booked", "复诊")]
    assert data["missing"] == ["还缺你的病种记录。"]
    assert data["start"] == [{"id": "chat:start:condition", "kind": "chat", "label": "说说我的病情"}]
    assert evidence == []
    body, text = course_tool(client, headers)
    assert body["say"] == "下一站：空腹抽血，11 月 20 日。" and text["data"]["missing"] == data["missing"]
    assert "start" not in text["data"]  # the model reads the map, not its buttons
    acted = client.post("/m/api/course-map/act", json={"action": "chat:start:condition"})
    assert acted.status_code == 200 and acted.json()["result"]["kind"] == "chat", acted.text
    hint = db.connect().execute("SELECT prompt_hint FROM inbox WHERE patient=? ORDER BY rowid DESC LIMIT 1",
                                (patient,)).fetchone()["prompt_hint"]
    assert "condition_record" in hint and "course_map" in hint
    # once a condition is recorded the map has no start button any more
    assert call(client, "condition_record", {"spec_id": "nsclc_egfr_tki", "request_id": "r26-start-recorded"},
                headers=headers)["ok"]
    assert "start" not in open_map(client, headers)


def test_partial_record_and_failed_lookups_show_what_is_missing(client, s1_home, monkeypatch, wall_clock):
    from superline.tools import knowledge

    (s1_home / "test-credentials" / "evimed.key").write_text(
        json.dumps({"base_url": "https://evidence.test/api", "key": "evidence-key"}))
    calls = []

    def down(request):
        calls.append(1)
        raise httpx.ConnectError("down", request=request)

    def broken(patient):
        raise RuntimeError("screening store unavailable")

    monkeypatch.setattr(knowledge, "transport", httpx.MockTransport(down))
    monkeypatch.setattr(trials, "prescreen_fits", broken)
    headers, patient = _enroll(client)
    assert call(client, "condition_record", {"spec_id": "nsclc_egfr_tki", "regimen": "奥希替尼",
                                             "request_id": "r25-lung-partial"}, headers=headers)["ok"]
    assert call(client, "ledger_add", {"point": "x_cea", "value": 4.2, "unit": "ng/mL", "observed_at": "2026-11-10",
                                       "request_id": "r25-cea-1110"}, headers=headers)["ok"]
    data = open_map(client, headers)
    assert any("开始日期" in line for line in data["missing"])
    assert data["now"]["goal"] == [] and data["now"]["marker"]["curve"] is None
    assert data["branches"][0]["chances"] == []
    signal = data["early_signals"][0]
    assert signal["threshold"] == pytest.approx(4.2 * 1.3, abs=1e-3)
    assert signal["basis_text"] == "按最低点 4.2 ng/mL（11 月 10 日）高 30% 算"
    assert data["next"][0]["date"] == "2026-12-08"
    assert data["branches"][0]["missing"] == ["指南暂时查不到，过一会儿再看。", "试验暂时查不到，过一会儿再看。"]
    assert data["branches"][0]["guidelines"] == [] and data["branches"][0]["trials"] is None
    assert len(calls) == 1
    open_map(client, headers)
    assert len(calls) == 1  # a failed lookup waits before it is tried again
    wall_clock.set((clock.real.now() + course_map.GUIDELINE_RETRY + timedelta(minutes=1)).isoformat())
    open_map(client, headers)
    assert len(calls) == 2


# --- actions, page, catalogue -------------------------------------------------------------------------------------

def test_actions_post_into_the_conversation_or_set_a_reminder(client, evidence, wall_clock):
    headers, patient = lung_account(client)
    data = open_map(client, headers)
    follow_up = next(row for row in data["next"] if row["kind"] == "follow_up")
    assert [action["id"] for action in follow_up["actions"]] == ["remind:follow_up", "chat:book:follow_up"]
    assert all(not key.startswith("_") for action in follow_up["actions"] for key in action)

    sent = client.post("/m/api/course-map/act", json={"action": "chat:book:follow_up"}).json()
    assert sent["ok"] and sent["result"]["kind"] == "chat" and "对话" in sent["message"]
    again = client.post("/m/api/course-map/act", json={"action": "chat:book:follow_up"}).json()
    assert again["result"]["message_id"] == sent["result"]["message_id"]
    inbox = client.get("/app/v1/inbox?wait=0", headers=headers).json()["messages"]
    message = next(row for row in inbox if row["id"] == sent["result"]["message_id"])
    assert message["kind"] == "task_receipt" and message["speak"] == "你点了路线图上的「约复查」，我来看看。"
    assert follow_up["date"] in message["prompt_hint"] and len(message["prompt_hint"]) <= 600
    trial = client.post("/m/api/course-map/act", json={"action": "chat:trials:progression"}).json()
    kinds = {row["id"]: row["kind"] for row in client.get("/app/v1/inbox?wait=0", headers=headers).json()["messages"]}
    assert kinds[trial["result"]["message_id"]] == "trial"

    reminded = client.post("/m/api/course-map/act", json={"action": "remind:follow_up"}).json()
    at = datetime.fromisoformat(reminded["result"]["reminder"]["at"])
    due = date.fromisoformat(follow_up["date"])
    now = clock.real.now()
    assert at > now and at.hour == course_map.REMINDER_HOUR and at.date() == max(due, now.date() if now.hour < 9
                                                                                  else now.date() + timedelta(days=1))
    assert reminded["message"].startswith("提醒设好了")
    repeated = client.post("/m/api/course-map/act", json={"action": "remind:follow_up"}).json()
    assert repeated["message"].startswith("这个提醒已经设过了")
    rows = db.connect().execute("SELECT text FROM reminders WHERE patient=?", (patient,)).fetchall()
    assert [row["text"] for row in rows] == [reminded["result"]["reminder"]["text"]]

    assert client.post("/m/api/course-map/act", json={"action": "chat:nowhere"}).status_code == 404
    assert client.post("/m/api/course-map/act", json={"action": 7}).status_code == 400
    client.cookies.clear()
    assert client.post("/m/api/course-map/act", json={"action": "chat:now"}).status_code == 401
    assert client.get("/m/api/course-map").status_code == 401


def test_an_estimate_never_reads_as_certain():
    assert course_map.percent_text(0.999, 100) == course_map.percent_text(1.0, 100) == "超过 99%"
    assert course_map.percent_text(0.001, 0) == course_map.percent_text(0.0, 0) == "不到 1%"
    assert course_map.percent_text(0.84, 84) == "84%"
    spec = wm.specs.get("prostate_post_rp")
    rows = course_map.goal_at(spec, {"p_by_week": [0.0] * 4 + [0.23] + [0.0] * 7 + [0.928] + [0.0] * 13 + [0.999]},
                              [4, 12, 26])
    assert [row["text"] for row in rows] == ["4 周内做到的可能 23%", "12 周内做到的可能 93%", "26 周内做到的可能 超过 99%"]
    assert [row["text"] for row in course_map.chances(spec.raw["course"]["branches"][0]["chance_zh"], rows)] == [
        "到第 4 周还没做到的可能 77%", "到第 12 周还没做到的可能 7%", "到第 26 周还没做到的可能 不到 1%"]


def test_reminder_time_is_nine_on_the_due_day_or_the_next_nine():
    now = datetime(2026, 11, 18, 8, 0, tzinfo=clock.TZ)
    assert course_map.reminder_time(date(2026, 11, 30), now) == datetime(2026, 11, 30, 9, tzinfo=clock.TZ)
    assert course_map.reminder_time(date(2026, 11, 10), now) == datetime(2026, 11, 18, 9, tzinfo=clock.TZ)
    late = datetime(2026, 11, 18, 10, 0, tzinfo=clock.TZ)
    assert course_map.reminder_time(date(2026, 11, 18), late) == datetime(2026, 11, 19, 9, tzinfo=clock.TZ)


def test_tool_page_routes_and_assets_are_registered(client):
    import superline.tools as tools
    from superline import pages

    catalogue = {tool["name"]: tool for tool in tools.CATALOGUE}
    tool = catalogue["course_map"]
    assert tool["group"] == "care" and tool["annotations"]["readOnlyHint"] is True
    assert tool["inputSchema"]["properties"] == {} and "course_map" in tools.HANDLERS
    assert "course_map" in catalogue["forecast"]["description"]
    names = [tool["name"] for tool in tools.CATALOGUE]
    assert names.index("course_map") < names.index("forecast")
    headers, _ = _enroll(client)
    assert "course_map" in {tool["name"] for tool in rpc(client, "tools/list", headers=headers).json()["result"]["tools"]}
    link = urlsplit(client.get("/app/v1/page-link", params={"page": "trajectory"}, headers=headers).json()["url"])
    page = client.get(f"{link.path}?{link.query}").text
    assert page.index('id="course"') < page.index('id="trajectory-content"')
    for asset in ("course.js", "course.css"):
        assert f"/static/m/{asset}?v={pages.ASSET_VERSIONS[asset]}" in page
        response = client.get(f"/static/m/{asset}?v={pages.ASSET_VERSIONS[asset]}")
        assert response.is_success and "immutable" in response.headers["cache-control"]
        assert not FORBIDDEN.search(response.text)


def test_course_code_holds_no_patient_or_disease_literals():
    seed = seeds.load("lung-demo")["profile"]
    literals = {seed["address_as"], HOSPITAL_DIRECTORY["name"], *(row[key] for row in seed["care_team"] for key in row)}
    literals |= {"CEA", "PSA", "奥希替尼", "肺癌", "前列腺", "用垫", "nsclc", "prostate", "x_cea", "x_pads"}
    files = [ROOT / "superline/course_map.py", ROOT / "web/m/course.js", ROOT / "web/m/course.css"]
    findings = [(path.name, literal) for path in files for literal in literals if literal in path.read_text("utf-8")]
    assert not findings


def test_building_the_map_never_rebuilds_the_population_and_stays_fast(client, evidence, monkeypatch):
    headers, patient = lung_account(client)
    asyncio.run(course_map.build(patient))  # warm the guideline cache and the trial catalogue

    def refused(*args, **kwargs):
        raise AssertionError("the course map must not build the population")

    monkeypatch.setattr(population, "init", refused)
    monkeypatch.setattr(population, "load_or_generate", refused)
    started = time.perf_counter()
    doc = asyncio.run(course_map.build(patient))
    elapsed = time.perf_counter() - started
    assert doc["now"]["goal"] and doc["branches"][0]["guidelines"]
    assert elapsed < 1.5, elapsed


def test_page_script_renders_full_partial_and_condition_free_maps():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    result = subprocess.run([node, "--test", "tests/r25_course_map.mjs"], cwd=ROOT, text=True, capture_output=True,
                            timeout=120)
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-2000:]
