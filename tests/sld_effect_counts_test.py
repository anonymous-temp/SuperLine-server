import pytest

from superline.integrations import matching
from superline.tools import trials
from tests.c3_support import sample_report
from tests.c3_tools_test import CTX, env, token

TRIAL = "NCT04972669"


def nine_criteria_report(eligibility, changes):
    report = sample_report(TRIAL, eligibility)
    report["openQuestions"] = []
    row = report["rows"][0]
    row["criteria"] = [
        {"criterionId": f"criterion:{i}", "kind": "inclusion" if i <= 5 else "exclusion",
         "verdict": changes.get(i, "satisfied" if 3 <= i <= 5 else "not-satisfied"),
         "reason": reason}
        for i, reason in enumerate((
            "手术时间超过了规定的范围", "每天使用的尿垫数量低于要求", "年龄符合要求",
            "手术方式符合要求", "漏尿类型符合要求", "没有经尿道前列腺切除术史",
            "没有做过盆腔放疗", "没有尿路感染", "没有其他相关手术史",
        ), 1)
    ]
    return report


@pytest.mark.parametrize("legacy", [False, True], ids=["new", "legacy"])
async def test_nine_criteria_counts_labels_speech_and_completion(env, legacy):
    report = nine_criteria_report("ineligible", {})
    store = env.ad.service.store

    class ReportExecutor:
        async def execute(self, ctx):
            return matching.map_report(report, TRIAL)

    if legacy:
        raw = matching.map_report(report, TRIAL)
        for key in ("pass", "blocks", "unknown"):
            raw["counts"].pop(key, None)
        for criterion in raw["criteria"]:
            criterion.pop("effect")
        job_id = store.create(CTX.patient, TRIAL, "summary")
        store.update(job_id, status="done", result=raw, finished=True)
        trials.notify_done(store.get(job_id))
    else:
        env.ad.service.executor = ReportExecutor()
        started = await trials.trial_match_start(CTX, {"trial_id": TRIAL, "confirm_token": token()})
        job_id = started["data"]["job_id"]
        await env.ad.service.wait_idle(5)

    result = await trials.trial_match_result(CTX, {"trial_id": TRIAL})
    run = result["data"]["runs"][0]
    counts = {"met": 3, "not_met": 6, "uncertain": 0, "not_applicable": 0,
              "total": 9, "pass": 7, "blocks": 2, "unknown": 0}
    assert (await env.ad.result(job_id))["counts"] == run["counts"] == counts
    assert run["count_text"] == "9 条里 2 条不符合"
    assert [c["verdict"] for c in run["criteria"]] == [
        "不符合", "不符合", "符合", "符合", "符合", *["没碰到排除条件"] * 4,
    ]
    say = result["say"]
    if legacy:
        assert "旧资料" in say and "得你点同意" in say
    else:
        assert "主要是 2 条参加条件不符合：手术时间超过了规定的范围；每天使用的尿垫数量低于要求" in say
        assert trials.NOTICE in say and "6 条" not in say

    page = next(item for item in trials.trials_view(CTX.patient)["trials"] if item["trial_id"] == TRIAL)
    msg = env.inbox.messages[0]
    card = env.cards.cards[msg["card"]]
    criteria = (page["match_history"][0] if legacy else page["match"])["criteria"]
    assert [(item["kind"], item["verdict"], item["reason"]) for item in criteria] == [
        (item["kind"], item["verdict"], item["reason"]) for item in run["criteria"]
    ]
    if legacy:
        assert run["historical"] and run["finished_at"] and "旧资料" in say
        assert page["match"] is None
        assert "旧核对" in msg["speak"] and card["data"]["match"] is None
        assert card["data"]["match_history"][0]["count_text"] == run["count_text"]
        assert "blocks" not in store.get(job_id)["result"]["counts"]
    else:
        assert page["match"]["count_text"] == run["count_text"]
        assert run["count_text"] in msg["speak"] and trials.NOTICE in msg["speak"]
        assert "手术时间超过了规定的范围" in card["data"]["match"]["blocks"][0]["reason"]
        assert all("手术时间超过了规定的范围" not in text for text in card["data"]["why"])
        assert run["count_text"] in card["data"]["next_step"]
        assert store.get(job_id)["result"]["counts"] == counts



@pytest.mark.parametrize(
    "eligibility, changes, counts, count_text, phrases",
    [
        ("eligible", {1: "satisfied", 2: "satisfied"}, (9, 0, 0), "9 条都没问题",
         ["9 条都没问题"]),
        ("uncertain", {1: "satisfied", 2: "unknown"}, (8, 0, 1), "9 条里 0 条不符合，1 条还说不准",
         ["还有 1 条说不准"]),
        ("ineligible", {3: "unknown", 7: "satisfied", 8: "satisfied"}, (4, 4, 1),
         "9 条里 4 条不符合，1 条还说不准", ["2 条参加条件不符合", "2 条碰到排除条件", "还有 1 条说不准"]),
    ],
)
async def test_effect_summary_variants(env, eligibility, changes, counts, count_text, phrases):
    report = nine_criteria_report(eligibility, changes)
    for criterion in report["rows"][0]["criteria"]:
        if criterion["verdict"] == "unknown":
            criterion["missingFact"] = "请补充检查结果"
        if criterion["criterionId"] in ("criterion:7", "criterion:8") and criterion["verdict"] == "satisfied":
            criterion["reason"] = f"排除原因 {criterion['criterionId'][-1]}"
    raw = matching.map_report(report, TRIAL)
    store = env.ad.service.store
    job_id = store.create(CTX.patient, TRIAL, "summary")
    store.update(job_id, status="done", result=raw, finished=True)
    result = await trials.trial_match_result(CTX, {})
    run = result["data"]["runs"][0]
    assert tuple(run["counts"][key] for key in ("pass", "blocks", "unknown")) == counts
    assert run["count_text"] == count_text
    # Jobs written straight to the store read as old checks: the speech is the short old-data line.
    assert "旧资料" in result["say"]
    say = trials._match_say("试验", matching.public_result(store.get(job_id)), "结果")
    assert all(phrase in say for phrase in phrases)
    if eligibility == "eligible":
        assert [c["verdict"] for c in run["criteria"]] == ["符合"] * 5 + ["没碰到排除条件"] * 4
    if counts[2]:
        pending = run["criteria"][counts[1]]
        assert pending["verdict"] == "还说不准" and pending["needs"] == "请补充检查结果"
    if counts[1]:
        assert [c["verdict"] for c in run["criteria"][:4]] == ["不符合", "不符合", "碰到排除条件", "碰到排除条件"]
        assert "排除原因 8" not in say
