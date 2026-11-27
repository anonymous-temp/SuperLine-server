import re
from threading import Event
from urllib.parse import urlsplit

from superline import ledger
from superline.wm import _service
from tests.s1_support import DEVICE, PATIENT, call, client, s1_home


def open_trajectory(client):
    url = urlsplit(client.get("/app/v1/page-link", params={"page": "trajectory"}, headers=DEVICE).json()["url"])
    response = client.get(f"{url.path}?{url.query}")
    assert response.is_success
    return response


def test_trajectory_history_does_not_require_peers(client, monkeypatch):
    from superline import wm

    def unavailable(_):
        raise AssertionError("history must not calculate peers")

    monkeypatch.setattr(wm, "peers", unavailable)
    ledger.add_fact(PATIENT, "x_pads", 2, "2026-11-16", "checkin")
    open_trajectory(client)
    response = client.get("/m/api/trajectory?include_peers=0")
    assert response.is_success
    data = response.json()
    assert data["ok"] and data["history"] and "peers" not in data
    assert data["errors"] == {}


def test_trajectory_cache_headers(client):
    assert client.get("/m/api/trajectory/peers").status_code == 401
    page = open_trajectory(client)
    assert page.headers["cache-control"] == "no-store"
    urls = set(re.findall(r'(?:src|href)="(/static/m/[^\"]+)"', page.text))
    assert {url.split("?")[0].rsplit("/", 1)[-1] for url in urls} >= {
        "trajectory.js", "api.js", "chart.js", "pages.css",
    }
    assert all("?v=" in url for url in urls)
    for url in urls:
        response = client.get(url)
        assert response.is_success
        assert response.headers["cache-control"] == "public, max-age=31536000, immutable"
        cached = client.get(url, headers={"If-None-Match": response.headers["etag"]})
        assert cached.status_code == 304 and cached.headers["cache-control"] == response.headers["cache-control"]
        for suffix in ("", "?v=old"):
            assert client.get(url.split("?")[0] + suffix).headers["cache-control"] == "public, max-age=0, must-revalidate"
    for path in ("/m/api/trajectory?include_peers=0", "/m/api/trajectory/peers", "/m/api/forecast?weeks=4&n=1"):
        response = client.get(path)
        assert response.is_success and "no-store" in response.headers["cache-control"]


def test_peers_are_computed_on_demand_and_after_committed_fact(s1_home, monkeypatch):
    """Nothing is warmed for a fixed patient: the asking patient's peers are computed when asked, and a
    committed fact changes the cache key so the next request recomputes."""
    from starlette.testclient import TestClient

    from superline.app import create_app

    calls = []
    compute = _service._compute_peers

    def record(pop, patient, k, now):
        result = compute(pop, patient, k, now)
        calls.append((patient, k, pop.external_revision))
        return result

    monkeypatch.setattr(_service, "_compute_peers", record)
    with TestClient(create_app()) as client:
        assert calls == []
        open_trajectory(client)
        first = client.get("/m/api/trajectory/peers").json()
        assert first["peers"]["estimate"] is True
        assert len(calls) == 1
        patient = calls[0][0]
        assert call(client, "checkin", {"pads": 8, "request_id": "sle-peers-checkin"})["ok"]
        second = client.get("/m/api/trajectory/peers").json()
        assert second["peers"]["position"]["percentile"] < first["peers"]["position"]["percentile"]
        assert len(calls) == 2 and calls[1][0] == patient
