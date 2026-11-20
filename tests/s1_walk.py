import json

from superline import db, wm
from superline.config import ROOT
from tests.s1_support import DEVICE, OPERATOR, call, client, s1_home


def test_tools_walk(client, monkeypatch, wall_clock):
    scenarios = []

    def predict(req, *, now):
        scenarios.append(req["scenario"])
        return {
            "patient": req["patient"], "scenario": req["scenario"], "n": req["n"], "weeks": req["weeks"],
            "start": {"week": 12, "pads": 2},
            "quantiles": {"weeks": [12, 13], "p10": [1, 1], "p50": [2, 1.8], "p90": [2.5, 2.2]},
            "goal": {"weeks_to_goal": {"median": 9}}, "model": {"estimate": True},
        }

    monkeypatch.setattr(wm, "predict", predict)
    steps = json.loads((ROOT / "contracts/fixtures/tools-walk.json").read_text())
    values = {}

    def replace(value):
        if isinstance(value, str) and value.startswith("$"):
            return values[value[1:]]
        if isinstance(value, list):
            return [replace(item) for item in value]
        if isinstance(value, dict):
            return {key: replace(item) for key, item in value.items()}
        return value

    def subset(actual, expected):
        if isinstance(expected, dict):
            for key, value in expected.items():
                subset(actual[key], value)
        elif isinstance(expected, list):
            for item in expected:
                if isinstance(item, dict):
                    assert any(all(candidate.get(k) == v for k, v in item.items()) for candidate in actual)
                else:
                    assert item in actual
        else:
            assert actual == expected

    for step in steps:
        args = replace(step.get("args", {}))
        if "name" in step:
            result = call(client, step["name"], args)
        elif "post" in step:
            response = client.post(step["post"], json=args, headers=OPERATOR if step.get("operator") else DEVICE)
            assert response.is_success, response.text
            result = response.json()
            if step["post"] == "/api/v1/clock":
                wall_clock.set("2026-11-20T08:00:00+08:00")
                assert client.get("/app/v1/inbox?wait=2", headers=DEVICE).json()["messages"]
        else:
            url = step["get"]
            for key, value in values.items():
                if isinstance(value, str):
                    url = url.replace("$" + key, value)
            response = client.get(url, headers=DEVICE)
            assert response.is_success, response.text
            result = response.json()
        subset(result, replace(step.get("expected", {})))
        for name, path in step.get("save", {}).items():
            value = result
            for key in path.split("."):
                value = value[key]
            values[name] = value
    conn = db.connect()
    rows = conn.execute("SELECT id FROM bookings WHERE proposal_id=? ORDER BY id", (values["proposal"],))
    assert [row["id"] for row in rows] == sorted(values["bookings"])
    assert conn.execute("SELECT count(*) FROM hospital_reports").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM inbox WHERE kind='lab_result'").fetchone()[0] == 1
    assert scenarios == [None, {"pfmt_sets_per_day": 3}]
