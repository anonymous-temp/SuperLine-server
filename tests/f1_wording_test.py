"""F1: nothing a patient or visitor reads suggests a simulation, demo or test."""
import json
import re

from superline import auth
from tests.s1_support import DEVICE, PATIENT, client, s1_home  # noqa: F401

FORBIDDEN = re.compile("|".join(["模" + "拟", "演" + "示", "测" + "试", "示" + "例", "样" + "例", "de" + "mo", "simul" + "at", "mo" + "ck"]), re.I)


def assert_clean(label, text):
    hit = FORBIDDEN.search(text)
    assert not hit, f"{label}: {text[max(0, hit.start() - 30):hit.end() + 30]!r}"


def test_hospital_and_patient_pages_have_no_demo_wording(client):  # noqa: F811
    client.post("/hospital/login", data={"card": "8843 0217", "name": "周建国"})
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
        assert_clean(path, json.dumps(client.get(path, params={"t": token}).json(), ensure_ascii=False))
    for asset in ("api.js", "chart.js", "trajectory.js", "foryou.js", "memory.js"):
        assert_clean(asset, client.get(f"/static/m/{asset}").text)
    assert_clean("inbox", json.dumps(client.get("/app/v1/inbox?wait=0", headers=DEVICE).json(), ensure_ascii=False))
