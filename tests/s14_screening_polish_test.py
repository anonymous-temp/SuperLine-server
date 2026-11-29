import json
from urllib.parse import urlsplit

import httpx

from scripts import m1_eval
from superline import ids, proxy
from superline.appapi import uploads
from superline.integrations import trials_v2
from superline.integrations.trials_v2 import screening
from tests.s1_support import DEVICE, call, client, s1_home
from tests.s89_support import REPORT, install_upstreams


async def test_screening_uses_known_facts_retries_invalid_grounding_and_replaces_stale_cache(tmp_db):
    row = trials_v2.normalize({
        "trial_id": "NCT09000001", "title_zh": "前列腺手术研究",
        "eligibility": {
            "inclusion": ["初治、计划接受根治性前列腺切除术", "确诊膀胱癌", "近期检查无活动性感染"],
            "exclusion": ["既往进行过根治性前列腺切除术"],
        },
    })
    facts = [
        {"field": "既往手术", "value": "机器人辅助根治性前列腺切除术", "date": "2026-08-23"},
        {"field": "病理类型", "value": "前列腺腺癌", "date": "2026-08-23"},
    ]
    store = trials_v2.Store(tmp_db)
    store.upsert([row])
    criteria = screening.criteria_for(row)
    facts_hash = screening.digest(facts)
    previous_key = screening.digest([1, row["last_update"], screening.digest(criteria), facts_hash])
    store.save_assessment("P000043", row["trial_id"], previous_key, {"what": "旧的初筛", "assessment": []})
    assert trials_v2.make_card(row, store=store, patient="P000043", facts_hash=facts_hash)["assessment"] is None

    attempts = 0

    def respond(request):
        nonlocal attempts
        attempts += 1
        prompt, payload = (message["content"] for message in json.loads(request.content)["messages"])
        for rule in ("diagnosis", "stage", "surgery", "medication", "dates", "not_met", "uncertain",
                     "planned and still pending", "condition under study", "exclusion"):
            assert rule in prompt
        assert json.loads(payload)["facts"] == [{"id": 1, **facts[0]}, {"id": 2, **facts[1]}]
        rows = [
            {"id": 1, "verdict": "not_met", "reason": "2026-08-23 已做根治术", "needs": None,
             "fact_ids": [99 if attempts == 1 else 1]},
            {"id": 2, "verdict": "not_met", "reason": "记录的病理诊断为前列腺腺癌", "needs": None, "fact_ids": [2]},
            {"id": 3, "verdict": "uncertain", "reason": "病历缺少近期感染评估", "needs": "需补充近期感染检查",
             "fact_ids": []},
            {"id": 4, "verdict": "met", "reason": "2026-08-23 已做根治术", "needs": None, "fact_ids": [1]},
        ]
        result = {"what": "研究前列腺手术", "criteria": rows}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(result)}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        model = screening.Model(http, "fixture-key")
        report = await screening.enrich(store, model, tasks=("screen",), facts=facts, patient="P000043")
        assert report["assessed"] == 1
        await screening.enrich(store, model, tasks=("screen",), facts=facts, patient="P000043")
    assert attempts == 2
    assert store.assessment("P000043", row["trial_id"],
                            screening.assessment_key(row, criteria, facts_hash)) is not None
    card = trials_v2.make_card(row, store=store, patient="P000043", facts_hash=facts_hash)
    assert [(r["verdict"], r["effect"]) for r in card["assessment"]] == [
        ("not_met", "blocks"), ("not_met", "blocks"), ("uncertain", "unknown"), ("met", "blocks"),
    ]


def test_screening_plain_mentions_missing_information_once():
    row = trials_v2.normalize({"trial_id": "NCT09000001", "title_zh": "术后训练研究",
                               "eligibility": {"inclusion": ["近期感染检查"], "exclusion": []}})
    result = {"what": "研究术后训练", "assessment": [{"effect": "unknown", "needs": "需补充近期感染检查"}]}
    status, _, plain, _, needs = trials_v2.view._state(row, result)
    assert status == "unknown" and needs == ["需补充近期感染检查"]
    assert plain == "研究术后训练。能不能参加还说不准。需补充近期感染检查。"
    result["assessment"][0]["needs"] = " 还需确认：近期感染检查。 "
    assert trials_v2.view._state(row, result)[2].count("近期感染检查") == 1


def test_foryou_uses_assessments_and_keeps_unscreened_trials_unknown(client):
    # The page lists trials for a recorded condition only, like the chat's trial_prescreen.
    from superline import profile as _profile
    _profile.put("P000043", "condition", {"spec_id": "prostate_post_rp", "condition_name": "前列腺癌"}, "patient_report")
    url = urlsplit(client.get("/app/v1/page-link", params={"page": "foryou"}, headers=DEVICE).json()["url"])
    assert client.get(f"{url.path}?{url.query}").is_success
    cards = client.get("/m/api/foryou?all=trials").json()["trials"]
    visible = {card["trial_id"] for card in cards}
    # A bladder-cancer trial is not offered to a prostate patient (it was, before the page used the condition).
    assert "NCT05067101" not in visible
    assert {"NCT04972669", "NCT07324798"} <= visible
    assert all(card["fit_status"] in {"possible", "unknown"} for card in cards)
    assert trials_v2.catalogue().get("NCT05067101")["conditions"] == ["Bladder Cancer"]
    assert call(client, "trial_match_result", {"trial_id": "NCT05067101"})["data"]["trial"]["trial_id"] == "NCT05067101"
    facts = screening.facts_for("P000043")
    assert any("腺癌" in str(fact["value"]) for fact in facts)
    assert screening.facts_for("P400001") == []


def test_upload_default_deadlines_and_retry_reasons(client, monkeypatch):
    timeouts = []
    real_timeout = uploads._timeout

    def timeout(name, default):
        timeouts.append((name, default))
        return real_timeout(name, default)

    monkeypatch.setattr(uploads, "_timeout", timeout)
    install_upstreams(monkeypatch)
    files = {"file": ("report.txt", REPORT.encode(), "text/plain")}

    def ocr_failure(exception, expected):
        with monkeypatch.context() as patch:
            def respond(request):
                raise exception("fixture failure", request=request)

            patch.setattr(uploads, "docs_transport", httpx.MockTransport(respond))
            response = client.post("/app/v1/uploads", headers=DEVICE, files=files)
            assert response.status_code == 503
            error = response.json()["error"]
            assert error["code"] == "unavailable" and error["reason"] == expected and error["retry"] is True

    ocr_failure(httpx.ReadTimeout, "ocr_timeout")
    ocr_failure(httpx.ConnectError, "ocr_unavailable")

    monkeypatch.setattr(proxy, "transport", httpx.MockTransport(lambda req: httpx.Response(504)))
    response = client.post("/app/v1/uploads", headers=DEVICE, files=files)
    assert response.status_code == 503 and response.json()["error"]["reason"] == "model_timeout"
    assert set(timeouts) == {("SUPERLINE_DOCS_TIMEOUT_S", 8.0), ("SUPERLINE_LAB_MODEL_TIMEOUT_S", 8.0)}


def test_eval_forecast_failure_and_reset_failure_leave_summary(tmp_path, monkeypatch):
    cases = {c["id"]: c for c in m1_eval.load_cases()}
    token, operator = "fixture-device-secret", "fixture-operator-secret"
    repetition = 0

    class Session:
        patient = m1_eval.EXPERIMENT_PATIENT
        prompt = ""
        catalogue = {}

        def __init__(self, client):
            self.client = client

        def chat(self, history):
            if "四周" in history[-1]["content"]:
                # A legal escaped JSON scalar can still be unencodable as raw UTF-8.
                return {"choices": [{"message": {"content": "恢复估计\ud800" + token}}]}
            return {"choices": [{"message": {"content": "好的。"}}]}

    def reset(client, operator_token):
        nonlocal repetition
        repetition += 1
        if repetition == 2:
            raise ValueError("patient reset did not complete")
        if repetition == 3:
            raise RuntimeError(f"Bearer {token} / sl_op={operator_token}")

    monkeypatch.setattr(m1_eval, "Session", Session)
    monkeypatch.setattr(m1_eval, "reset_patient", reset)
    transport = httpx.MockTransport(lambda req: httpx.Response(
        200, json={"today": "2026-11-20", "text": "今天用了2片"}))
    with httpx.Client(base_url="http://unit.test", transport=transport) as http:
        summary = m1_eval.run(http, [cases["forecast"], cases["overview"]], tmp_path, token,
                              reset=True, operator_token=operator)
    assert len(summary) == 4 and json.loads((tmp_path / "summary.json").read_text()) == summary
    assert summary[0]["turns"][0]["issues"] == ["run_error:UnicodeEncodeError:turn: invalid Unicode in response"]
    assert any("ValueError" in issue and "reset" in issue for issue in summary[1]["turns"][0]["issues"])
    assert any("RuntimeError" in issue for issue in summary[2]["turns"][0]["issues"])
    assert (tmp_path / "overview-2.json").exists()
    assert all(token not in path.read_text() and operator not in path.read_text() for path in tmp_path.glob("*.json"))


def test_eval_accepts_snapshot_and_checks_sunday_reply_without_proposal():
    cases = {c["id"]: c for c in m1_eval.load_cases()}
    lab = cases["lab-history"]["turns"][0]
    assert lab["required"] == [] and lab["tolerated"] == ["ledger_query"]
    assert cases["lab-history"]["turns"][1]["required"] == ["ledger_query"]
    sunday = cases["booking-sunday"]["turns"][0]
    assert sunday["required"] == [] and "booking_propose" in sunday["allowed"]
    assert m1_eval.sunday_reply_issues("周日不开放，周一可以约。") == []
    assert m1_eval.sunday_reply_issues("星期天休息。最近可约时段：\n- 11 月 23 日早上。") == []
    assert m1_eval.sunday_reply_issues("周日没有门诊，下次再约。") == ["missing_sunday_alternative"]
    assert m1_eval.sunday_reply_issues("周日不开放，周一也不开放。") == ["missing_sunday_alternative"]
    assert m1_eval.sunday_reply_issues("可以帮您安排。") == ["missing_sunday_closure", "missing_sunday_alternative"]

    class Session:
        prompt = ""
        catalogue = {}

        def __init__(self, http, reply):
            self.client = http
            self.reply = reply

        def chat(self, history):
            return {"choices": [{"message": {"content": self.reply}}]}

    transport = httpx.MockTransport(lambda req: httpx.Response(
        200, json={"today": "2026-11-20", "text": "2026-11-13 总 PSA 0.03 ng/mL"}))
    with httpx.Client(base_url="http://unit.test", transport=transport) as http:
        for case_id, reply, issues in [
            ("lab-history", "11月13日的总 PSA 是0.03 ng/mL。", []),
            ("booking-sunday", "周日不开放，周一可以约。", []),
            ("booking-sunday", "周日不开放。", ["missing_sunday_alternative"]),
        ]:
            case = cases[case_id]
            records = []
            m1_eval.run_case(Session(http, reply), {**case, "turns": case["turns"][:1]}, records, None)
            assert records[0]["issues"] == issues and not records[0]["tools"]
