from time import monotonic, sleep
from urllib.parse import urlsplit

from superline.integrations import trials_catalogue
from tests.s1_support import DEVICE, call, client, confirm, s1_home


def test_foryou_keeps_matched_trial_and_title_consistent_across_entrypoints(client):
    # The uncapped v2 list retains the same trial while its platform match advances.
    trial_id = "NCT04972669"
    url = client.get("/app/v1/page-link", params={"page": "foryou"}, headers=DEVICE).json()["url"]
    signed = urlsplit(url)
    assert client.get(f"{signed.path}?{signed.query}").is_success
    before = next(t for t in client.get("/m/api/foryou").json()["trials"] if t["trial_id"] == trial_id)
    assert before["match"] is None

    consent = client.get(f"/app/v1/consents/{trial_id}", headers=DEVICE).json()
    assert consent["title"] == trials_catalogue.get(trial_id)["title_zh"]
    assert consent["title"] != trials_catalogue.get("ChiCTR2100042500")["title_zh"]
    token = confirm(client, trial_id, kind="trial").json()["confirm_token"]
    started = call(client, "trial_match_start", {"trial_id": trial_id, "confirm_token": token, "request_id": "slc-foryou"})
    assert started["ok"] and started["data"]["title"] == consent["title"]
    assert f"大约 {consent['duration_min_est']} 分钟" in started["say"]
    # Round 4 say-do: the receipt reports the stage reached (queued, ETA), not a promise of a later action.
    assert "核对队列" in started["say"] and "出结果" in started["say"]

    deadline = monotonic() + 5
    while True:
        response = client.get("/m/api/foryou").json()
        item = next(trial for trial in response["trials"] if trial["trial_id"] == trial_id)
        if item["match"]["status"] == "done":
            break
        assert monotonic() < deadline
        sleep(.01)

    assert before["title"] == item["title"] == item["match"]["title"] == consent["title"]
    assert before["fit_status"] == "unknown"
    assert item["fit_status"] == "ineligible"
    counts = item["match"]["counts"]
    assert counts["blocks"] + counts["unknown"] + counts["pass"] == counts["total"]
    assert "研究医生判断" in item["match"]["notice"]
    result = call(client, "trial_match_result", {"trial_id": trial_id})
    assert item["title"][:24] in result["say"]
    assert item["match"]["count_text"] == result["data"]["runs"][0]["count_text"]
