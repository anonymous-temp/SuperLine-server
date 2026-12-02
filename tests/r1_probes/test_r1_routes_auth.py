"""R1 probes: route assembly, authentication on every route, patient-page wiring.

Each test asserts the CORRECT behaviour; a failing test demonstrates the defect named in its docstring.
"""
import re
from collections import Counter
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.routing import Mount, WebSocketRoute
from starlette.websockets import WebSocketDisconnect

from superline import bus
from tests.s1_support import DEVICE, OPERATOR, OTHER, PATIENT, call, client, s1_home  # noqa: F401

WRONG_DEVICE = {"Authorization": "Bearer not-a-device"}
WRONG_OPERATOR = {"Cookie": "sl_op=wrong-operator-token"}
# /app/v1/auth/methods only names the sign-in methods; the first-run page asks before it has an account.
PUBLIC = {"/healthz", "/inputbase/voice-input/health", "/", "/legal/privacy", "/legal/terms", "/legal/version",
          "/app/v1/auth/methods"}


def page_token(client, headers=DEVICE, page="trajectory"):
    url = client.get(f"/app/v1/page-link?page={page}", headers=headers).json()["url"]
    return parse_qs(urlsplit(url).query)["t"][0]


def _routes(app):
    for route in app.routes:
        if isinstance(route, Mount):
            continue
        path = re.sub(r"\{[^}]+\}", "1", route.path).replace("/book/1", "/book/lab")
        if isinstance(route, WebSocketRoute):
            yield "WS", route.path, path
            continue
        for method in sorted(route.methods - {"HEAD"}):
            yield method, route.path, path


def test_r1_d01_no_shadowed_routes(client):
    """R1-D01: two packages register the same GET /m/api/* paths; the first (S1 appapi/pages.py) wins and
    S4's handlers (superline/pages) are unreachable in the assembled app."""
    seen = Counter((method, template) for method, template, _ in _routes(client.app))
    assert [key for key, n in seen.items() if n > 1] == []


def test_r1_d01_trajectory_page_gets_s4_shape(client):
    """R1-D01: web/m/trajectory.js reads data.history / data.peers / data.tasks; the assembled app serves S1's
    stub shape {timeline, bookings, proposals} instead, so 我的轨迹 shows no history, no peers, no tasks."""
    token = page_token(client)
    body = client.get(f"/m/api/trajectory?t={token}").json()
    assert {"history", "peers", "tasks"} <= body.keys(), sorted(body)


def test_r1_d01_forecast_page_two_futures_differ(client):
    """R1-D01: web/m/trajectory.js asks /m/api/forecast?scenario=current|training. S1's shadowing handler ignores
    `scenario` (it only knows pfmt_sets_per_day), so both futures on 我的轨迹 are the same curve."""
    token = page_token(client)

    def first_line(name):
        lines = [line for line in client.get(f"/m/api/forecast?scenario={name}&weeks=16&n=200&t={token}").text.splitlines()
                 if line.strip()]
        return lines[0]

    def scenario_of(line):
        import json
        return json.loads(line).get("scenario")

    assert scenario_of(first_line("training")) != scenario_of(first_line("current"))


def test_r1_auth_every_route_rejects_wrong_credentials(client):
    """Every non-public route rejects anonymous, wrong device token, wrong operator cookie, wrong ?k= and a
    forged page token; device tokens do not open operator routes and the operator cookie does not open device routes."""
    failures = []
    for method, template, path in _routes(client.app):
        if path in PUBLIC or path in {"/app/v1/version", "/download-qr.svg"}:
            continue
        for label, kwargs in (
            ("anonymous", {}), ("wrong-device", {"headers": WRONG_DEVICE}), ("wrong-operator", {"headers": WRONG_OPERATOR}),
            ("wrong-k", {"params": {"k": "nope"}}), ("forged-page", {"params": {"t": "P000043.9999999999.AAAA"}}),
        ):
            if method == "WS":
                with pytest.raises(WebSocketDisconnect):
                    with client.websocket_connect(path, **kwargs):
                        pytest.fail("unauthenticated socket accepted")
                continue
            r = client.request(method, path, follow_redirects=False, **kwargs)
            if r.status_code != 401:
                failures.append((label, method, path, r.status_code))
        is_operator = template.startswith(("/api/v1/", "/wm/v1/", "/admin/"))
        is_device = template.startswith(("/app/v1/", "/mcp", "/v1/"))
        if method == "WS":
            if is_device:  # the realtime call: the operator cookie does not open a device socket either
                with pytest.raises(WebSocketDisconnect):
                    with client.websocket_connect(path, headers=OPERATOR):
                        pytest.fail("operator cookie opened a device socket")
            continue
        if is_operator:
            r = client.request(method, path, headers=DEVICE, follow_redirects=False)
            if r.status_code != 401:
                failures.append(("device-on-operator", method, path, r.status_code))
        if is_device:
            r = client.request(method, path, headers=OPERATOR, follow_redirects=False)
            if r.status_code != 401:
                failures.append(("operator-on-device", method, path, r.status_code))
    assert failures == []


def test_r1_auth_cross_patient_objects(client):
    """Another patient's device token cannot read or act on P000043's card, proposal, inbox message or upload."""
    proposal = call(client, "booking_propose", {"request_id": "r1-cross-01", "items": [
        {"service": "lab", "date": "2026-11-19", "time": "07:30"}]})
    ref, card = proposal["data"]["proposal_id"], proposal["card"]
    assert client.get(f"/app/v1/cards/{card}", headers=OTHER).status_code == 404
    assert client.get(f"/app/v1/proposals/{ref}", headers=OTHER).status_code == 404
    r = client.post("/app/v1/confirm", headers=OTHER, json={"kind": "proposal", "ref": ref, "decision": "confirm"})
    assert r.status_code == 404 and "confirm_token" not in r.json()
    # P000044 cannot decline P000043's proposal either
    r = client.post("/app/v1/confirm", headers=OTHER, json={"kind": "proposal", "ref": ref, "decision": "decline"})
    assert r.status_code == 404
    assert client.get(f"/app/v1/proposals/{ref}", headers=DEVICE).json()["status"] == "held"
    # page token of P000044 shows P000044's data only
    other = page_token(client, OTHER)
    body = client.get(f"/m/api/ledger?t={other}").json()
    assert all(f["patient"] == "P000044" for f in body["facts"])


def test_r1_page_token_signed_by_other_device_rejected(client):
    """A page token whose payload names P000043 but is signed with P000044's device token is rejected."""
    import base64
    import hmac as _hmac
    payload = "P000043.9999999999"
    sig = base64.urlsafe_b64encode(_hmac.digest(b"patient-two", payload.encode(), "sha256")).decode().rstrip("=")
    assert client.get(f"/m/api/ledger?t={payload}.{sig}").status_code == 401


def test_r1_d02_page_memory_writes_bypass_c1_filter_and_events(client):
    """R1-D02: S4's POST /m/api/memory/remember|forget call the adapter directly: no ledger-fact filter
    (07-integrations: C1 drops lines that look like ledger facts) and no xiaoyin.memory_add/forget events."""
    token = page_token(client, page="memory")
    seen = []
    unsubscribe = bus.subscribe(lambda event: seen.append(event["kind"]))
    try:
        r = client.post(f"/m/api/memory/remember?t={token}", json={"text": "PSA 0.03 ng/mL", "category": "about"})
        accepted = r.status_code == 200 and r.json().get("ok")
        assert r.status_code == 404
        remembered = call(client, "mem_remember", {"request_id": "r1-memory-event", "text": "喜欢早上散步", "category": "habit"})
        line_id = remembered["data"]["line_id"]
        if line_id:
            client.post(f"/m/api/memory/forget?t={token}", json={"line_id": line_id})
    finally:
        unsubscribe()
    assert not accepted, "a ledger fact was stored in the memory capsule through the page"
    assert "xiaoyin.memory_add" in seen and "xiaoyin.memory_forget" in seen, seen


def test_r1_d01_foryou_and_memory_pages_get_s4_shape(client):
    """R1-D01: web/m/foryou.js reads data.news / data.trials / data.notice and web/m/memory.js reads data.forgotten;
    the shadowing S1 handlers return {cards} and {groups,labels,total}: 给你看看 always says there is nothing and
    forgotten lines can never be restored from 我的记忆."""
    token = page_token(client, page="foryou")
    foryou = client.get(f"/m/api/foryou?t={token}").json()
    memory = client.get(f"/m/api/memory?t={token}").json()
    assert {"news", "trials", "notice"} <= foryou.keys(), sorted(foryou)
    assert "forgotten" in memory, sorted(memory)
