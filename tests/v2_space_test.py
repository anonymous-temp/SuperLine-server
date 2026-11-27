import json
import re
import struct
from urllib.parse import urljoin

import pytest
from starlette.testclient import TestClient

from superline import app, config

BASE = "/static/line/space/"
TOKEN = "isolated-space-test"


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(config.CONFIG, "secret", lambda name: TOKEN if name == "operator.token" else None)
        patch.setattr(config.CONFIG, "home", tmp_path_factory.mktemp("space-home"))
        with TestClient(app.create_app(), cookies={"sl_op": TOKEN}) as test_client:
            yield test_client


@pytest.mark.parametrize("page", ["index.html", "dev/replay.html?script=seven-motions"])
def test_space_entrypoint_module_graph(client, page):
    url = BASE + page
    response = client.get(url)
    assert response.status_code == 200
    assert '<html lang="zh-CN">' in response.text
    modules = re.findall(r'<script type="module" src="([^"]+)"', response.text)
    styles = re.findall(r'<link rel="stylesheet" href="([^"]+)"', response.text)
    assert len(modules) == 1
    assert len(styles) == 2
    assert all(client.get(urljoin(url, sheet)).status_code == 200 for sheet in styles)
    import_map = re.search(r'<script type="importmap">(.+?)</script>', response.text, re.S)
    imports = json.loads(import_map.group(1))["imports"]
    pending = [urljoin(url, modules[0])]
    visited = set()
    while pending:
        path = pending.pop()
        if path in visited:
            continue
        visited.add(path)
        asset = client.get(path)
        assert asset.status_code == 200, path
        assert "javascript" in asset.headers["content-type"], path
        source = re.sub(r'/\*.*?\*/', '', asset.text, flags=re.S)
        for module in re.findall(r'(?:from\s*|import\s*)[\'"]([^\'"]+)[\'"]', source):
            pending.append(imports.get(module, urljoin(path, module)))
    assert BASE + "mount.js" in visited
    assert BASE + "source.js" in visited
    assert not any("/trial/" in path for path in visited)


def test_space_cookie_reads_real_population_and_streaming_model(client):
    client.cookies.clear()
    assert client.get("/api/v1/snapshot").status_code == 401
    response = client.get("/api/v1/snapshot", params={"k": TOKEN})
    assert response.status_code == 200
    assert "HttpOnly" in response.headers["set-cookie"]
    assert response.json()["seq"] > 0
    stale = client.get("/api/v1/stream", params={"after": 0})
    assert stale.status_code == 200
    assert stale.text.startswith("event: reset\n")
    layout = client.get("/api/v1/layout").json()
    assert layout["mode"] == "level"
    assert len(layout["clusters"]) == 6
    assert len(layout["doctor_clusters"]) == 8
    for path in ["stars/overview.bin", "doctors/overview.bin", "stars/cluster.bin?group=2&offset=0"]:
        binary = client.get("/api/v1/" + path)
        assert binary.status_code == 200
        magic, version, count, stride = struct.unpack_from("<4I", binary.content)
        assert (magic, version, stride) == (0x534C5354, 1, 20)
        assert count > 0 and len(binary.content) == 16 + 20 * count
    person = client.get("/api/v1/patients/P000043").json()
    orbit = client.get("/api/v1/patients/P000043/orbit").json()
    assert person["patient"] == orbit["patient"] == "P000043"
    assert orbit["doctors"][0]["id"] == person["doctor"]["id"]
    forecast = client.post("/wm/v1/predict", json={"patient": "P000043", "stream": True, "n": 1000, "weeks": 16})
    assert forecast.status_code == 200
    lines = [json.loads(line) for line in forecast.text.splitlines()]
    assert lines[0]["model"]["estimate"] is True
    assert len(lines[1]["paths"]) == 40
    assert sum(len(line["paths"]) for line in lines if line["type"] == "paths") == 1000
    assert [line["type"] for line in lines[-2:]] == ["summary", "end"]


def test_space_replay_script_is_served(client):
    response = client.get(BASE + "dev/seven-motions.json")
    assert response.status_code == 200
    script = response.json()
    assert script["patient"] == "P000043"
    assert script["steps"][-1]["action"] == "overview"
    kinds = {event["kind"] for step in script["steps"] for event in step.get("events", [])}
    assert {"system.forecast", "patient.level", "xiaoyin.memory_add", "xiaoyin.memory_forget",
            "frontier.publish", "xiaoyin.news_push", "trial.prescreen", "trial.match_result"} <= kinds
