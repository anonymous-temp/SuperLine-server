"""F1: nothing a patient or visitor reads suggests a simulation, demo or test."""
import json
import re

from superline import auth, profile
from tests.s1_support import DEVICE, PATIENT, client, s1_home  # noqa: F401

FORBIDDEN = re.compile("|".join(["演" + "示", "测" + "试", "示" + "例", "样" + "例", "de" + "mo", "simul" + "at", "mo" + "ck"]), re.I)


def assert_clean(label, text):
    hit = FORBIDDEN.search(text)
    assert not hit, f"{label}: {text[max(0, hit.start() - 30):hit.end() + 30]!r}"


def test_hospital_and_patient_pages_have_no_demo_wording(client):  # noqa: F811
    credentials = {"card": "9307 1174", "name": "何宁"}
    profile.put(PATIENT, "hospital_login", credentials, "test")
    assert client.post("/hospital/login", data=credentials, follow_redirects=False).status_code == 303
    for path in ("/hospital/", "/hospital/departments", "/hospital/notices", "/hospital/book/lab", "/hospital/mine",
                 "/hospital/reports", "/hospital/visits"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert_clean(path, response.text)
        if path == "/hospital/":
            assert "就诊服务" in response.text
    client.cookies.clear()
    token = auth.mint_page_token(PATIENT, ttl_s=3600)
    for path in ("/m/trajectory", "/m/memory", "/m/foryou"):
        assert_clean(path, client.get(path, params={"t": token}).text)
        client.cookies.clear()
    for path in ("/m/api/trajectory", "/m/api/foryou", "/m/api/memory"):
        data = client.get(path, params={"t": token}).json()
        if path == "/m/api/foryou":
            # Registry records contain verbatim medical text. Check the generated patient copy.
            data["trials"] = [{key: row[key] for key in ("plain", "fit", "next_step", "assessment_status")}
                              for row in data["trials"]]
        assert_clean(path, json.dumps(data, ensure_ascii=False))
    for asset in ("api.js", "chart.js", "trajectory.js", "foryou.js", "memory.js"):
        assert_clean(asset, client.get(f"/static/m/{asset}").text)
    assert_clean("inbox", json.dumps(client.get("/app/v1/inbox?wait=0", headers=DEVICE).json(), ensure_ascii=False))


def test_full_app_serves_the_patient_page_data_handlers(client):  # noqa: F811
    """The /m/api routes of superline.pages must not be shadowed by another route set."""
    token = auth.mint_page_token(PATIENT, ttl_s=3600)
    foryou = client.get("/m/api/foryou", params={"t": token}).json()
    assert {"news", "trials", "notice"} <= set(foryou)
    trajectory = client.get("/m/api/trajectory", params={"t": token}).json()
    assert {"history", "peers", "tasks"} <= set(trajectory)
    scenarios = {}
    for name in ("current", "training"):
        text = client.get("/m/api/forecast", params={"t": token, "scenario": name, "weeks": 40, "n": 20}).text
        scenarios[name] = [json.loads(x) for x in text.splitlines()]
    assert scenarios["current"][0]["scenario"] is None
    assert scenarios["training"][0]["scenario"] == {"pfmt_sets_per_day": 3}
