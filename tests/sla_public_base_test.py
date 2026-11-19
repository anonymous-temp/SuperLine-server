from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from starlette.testclient import TestClient
from uvicorn import Config as UvicornConfig

from superline import auth
from superline.app import create_app
from superline.appapi import store
from superline.config import CONFIG, Config
from superline.population import api as population_api


BRIDGE = "http://172.17.0.1:8791"
PUBLIC = "https://85.189.66.192"
TOKEN = "device-test-token"
PATIENT = "P000043"
PROXY_HEADERS = {
    "X-Forwarded-Proto": "https",
    "X-Forwarded-Host": "85.189.66.192",
    "X-Forwarded-For": "198.51.100.7",
}


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("SUPERLINE_PUBLIC_BASE", BRIDGE)
    monkeypatch.setenv("SUPERLINE_PUBLIC_BASES", f"{PUBLIC}, {BRIDGE}/")
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "")
    monkeypatch.setattr(CONFIG, "public_base", BRIDGE)
    monkeypatch.setattr(CONFIG, "public_bases", Config().public_bases)
    monkeypatch.setattr(auth, "_devices", lambda: {TOKEN: PATIENT})
    monkeypatch.setattr(auth, "operator_token", lambda: "operator-test-token")
    # Exercise the same Uvicorn proxy-header layer used by the CLI.
    server = UvicornConfig(create_app())
    server.load()
    return server.loaded_app


@pytest.mark.parametrize(("peer", "host", "headers", "expected"), [
    ("172.17.0.7", "172.17.0.1:8791", {}, BRIDGE),
    ("127.0.0.1", "127.0.0.1:8791", PROXY_HEADERS, PUBLIC),
    ("::1", "localhost:8791", PROXY_HEADERS, PUBLIC),
    ("172.17.0.7", "unlisted.test", {}, BRIDGE),
    ("172.17.0.7", "172.17.0.1:8791", PROXY_HEADERS, BRIDGE),
    ("127.0.0.1", "127.0.0.1:8791", {**PROXY_HEADERS, "X-Forwarded-Host": "unlisted.test"}, BRIDGE),
], ids=["direct-bridge", "loopback-proxy", "ipv6-loopback-proxy", "unlisted-host",
        "nonlocal-forwarding", "unlisted-forwarded-host"])
def test_request_origin_drives_bootstrap_and_signed_page_links(app, peer, host, headers, expected):
    client = TestClient(app, client=(peer, 44000),
                        headers={"Host": host, "Authorization": f"Bearer {TOKEN}", **headers})
    bootstrap = client.get("/app/v1/bootstrap")
    assert bootstrap.status_code == 200
    data = bootstrap.json()
    assert data["model"]["base_url"] == f"{expected}/v1"
    assert data["mcp"]["url"] == f"{expected}/mcp"
    assert data["pages"] == {name: f"{expected}/m/{name}" for name in ("trajectory", "memory", "foryou")}
    page = client.get("/app/v1/page-link?page=trajectory")
    assert page.status_code == 200
    link = page.json()["url"]
    assert link.startswith(f"{expected}/m/trajectory?t=")
    assert auth.check_page_token(urlsplit(link).query.removeprefix("t=")) == PATIENT
    redirect = client.get("/m/trajectory/", follow_redirects=False)
    assert redirect.headers["location"] == f"{expected}/m/trajectory"


def test_default_allowlist_is_the_configured_fallback(monkeypatch):
    monkeypatch.setenv("SUPERLINE_PUBLIC_BASE", PUBLIC)
    monkeypatch.delenv("SUPERLINE_PUBLIC_BASES", raising=False)
    assert Config().public_bases == (PUBLIC,)


def test_operator_proxy_uses_secure_cookie_and_relative_redirect(app):
    client = TestClient(app, client=("127.0.0.1", 44000), headers=PROXY_HEADERS)
    response = client.get("/line/?k=operator-test-token&mode=2d", follow_redirects=False)
    assert response.headers["location"] == "/static/line/index.html?mode=2d"
    assert "Secure" in response.headers["set-cookie"]


def test_live_stream_and_inbox_disable_proxy_buffering(app, monkeypatch):
    stream = SimpleNamespace(released=1, seq=1, after=lambda _: None)
    monkeypatch.setattr(population_api, "state", lambda: SimpleNamespace(stream=stream))
    monkeypatch.setattr(store, "inbox", lambda patient, since: [])
    client = TestClient(app, client=("127.0.0.1", 44000), headers=PROXY_HEADERS)
    line = client.get("/api/v1/stream?k=operator-test-token&after=0")
    assert line.status_code == 200 and "event: reset" in line.text
    inbox = client.get("/app/v1/inbox?wait=0", headers={"Authorization": f"Bearer {TOKEN}"})
    assert inbox.status_code == 200 and inbox.json()["messages"] == []
    for response in (line, inbox):
        assert response.headers["X-Accel-Buffering"] == "no"
        assert response.headers["Cache-Control"] == "no-cache"
