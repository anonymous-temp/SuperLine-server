"""R1 probes: SSE reconnect, model-proxy secret hygiene, clock persistence window, visible wording."""
import time

import httpx
import pytest

from superline import bus, clock, db, population, proxy
from superline.config import CONFIG
from tests.s1_support import DEVICE, OPERATOR, PATIENT, call, client, confirm, propose, s1_home  # noqa: F401


def _sse_events(client, headers):
    events = []
    with client.stream("GET", "/api/v1/stream", headers={**OPERATOR, **headers}) as response:
        assert response.status_code == 200
        kind = None
        for line in response.iter_lines():
            if line.startswith("event:"):
                kind = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                events.append(kind)
                if kind == "reset" or len(events) >= 3:
                    break
    return events


def test_r1_sse_reconnect_semantics(client):
    """Last-Event-ID older than the 600-batch window or newer than the server's seq -> `reset`; a valid id resumes."""
    stream = population.get_state().stream
    assert _sse_events(client, {"Last-Event-ID": "1"}) == ["reset"]
    assert _sse_events(client, {"Last-Event-ID": str(stream.seq + 10_000)}) == ["reset"]
    assert _sse_events(client, {"Last-Event-ID": "not-a-number"}) == ["reset"]
    call(client, "checkin", {"request_id": "r1-sse-0001", "pads": 1})
    deadline = time.monotonic() + 5
    while not stream.history and time.monotonic() < deadline:
        time.sleep(.1)
    assert stream.history, "no batch released"
    first = stream.history[0]["seq"]
    resumed = stream.after(first - 1)
    assert resumed and resumed[0]["seq"] == first


@pytest.mark.parametrize("status,stream", [(401, False), (503, True)])
def test_r1_d09_proxy_passes_upstream_error_body_with_server_key(client, monkeypatch, status, stream):
    """R1-D09: upstream error bodies are passed through verbatim (08: 'upstream errors are passed through'). Vendor
    401 bodies can echo the rejected key; the server's DeepSeek key then reaches the phone (and the model context)."""
    (CONFIG.secrets_dir / "deepseek.key").write_text("sk-server-secret-1234567890")

    def upstream(request):
        key = request.headers["authorization"].split()[-1]
        return httpx.Response(status, json={"error": {"message": f"Authentication Fails, Your api key: {key} is invalid"}},
                              headers={"X-Request-Id": key, "Retry-After": key})

    monkeypatch.setattr(proxy, "transport", httpx.MockTransport(upstream))
    r = client.post("/v1/chat/completions", headers=DEVICE, json={"model": "deepseek-flash", "stream": stream, "messages": [
        {"role": "user", "content": "你好"}]})
    assert r.status_code == status
    assert r.json()["error"]["message"].startswith("现在取不到模型服务")
    assert "sk-server-secret" not in r.text and "sk-server-secret" not in str(r.headers)
    log = (CONFIG.home / "logs" / "superline.log")
    assert "sk-server-secret" not in (log.read_text() if log.exists() else "")


def test_r1_d10_persisted_clock_lags_committed_writes(client):
    """R1-D10: the clock is persisted every 5 wall seconds (app.persist) while writes commit with recorded_at =
    clock.now(). At rate 300 a crash inside that window restores a clock up to 25 simulated minutes behind facts
    and inbox rows already committed, i.e. the restored server holds 'future' facts (03-ledger rule 3)."""
    assert client.post("/api/v1/clock", headers=OPERATOR, json={"rate": 300}).is_success
    time.sleep(1.2)
    call(client, "checkin", {"request_id": "r1-clk-0001", "pads": 1})
    conn = db.connect()
    saved = conn.execute("SELECT value FROM meta WHERE key='clock'").fetchone()[0].split("|")[0]
    recorded = conn.execute("SELECT max(recorded_at) FROM facts WHERE patient=?", (PATIENT,)).fetchone()[0]
    assert saved >= recorded, (saved, recorded)
    written = next(e for e in reversed(bus.recent(2000)) if e["kind"] == "patient.checkin" and e["actor"]["id"] == PATIENT)
    assert int(conn.execute("SELECT value FROM meta WHERE key='event_hwm'").fetchone()[0]) > written["id"]


def test_r1_d11_no_simulation_wording_in_model_visible_inbox(client):
    """R1-D11 (same class as the known hospital-footer 模拟 issue): the lab_result inbox prompt_hint says
    '模拟随访检验结果已入账' and the lab.diff card carries simulated:true; the model reads prompt_hint verbatim."""
    ref = propose(client, "r1-word-p01", service="lab", date="2026-11-19", time="07:30")
    token = confirm(client, ref).json()["confirm_token"]
    assert call(client, "booking_submit", {"request_id": "r1-word-s01", "proposal_id": ref, "confirm_token": token})["ok"]
    assert client.post("/api/v1/clock", headers=OPERATOR, json={"advance_days": 2.1}).is_success
    messages = client.get("/app/v1/inbox?wait=0", headers=DEVICE).json()["messages"]
    labs = [m for m in messages if m["kind"] == "lab_result"]
    assert labs
    card = client.get(f"/app/v1/cards/{labs[0]['card']}", headers=DEVICE).json()
    visible = labs[0]["speak"] + labs[0]["prompt_hint"]
    assert "模拟" not in visible and "simulated" not in card["data"], (visible, card["data"].keys())


def test_r1_d12_trial_confirmation_minted_for_unknown_trial(client):
    """R1-D12: POST /app/v1/confirm {kind: trial} mints a credential for any string, without checking that the trial
    exists or that the consent summary was fetched (GET /app/v1/consents/{id} returns 404 for the same ref)."""
    assert client.get("/app/v1/consents/NOT-A-TRIAL", headers=DEVICE).status_code == 404
    r = client.post("/app/v1/confirm", headers=DEVICE, json={"kind": "trial", "ref": "NOT-A-TRIAL", "decision": "confirm"})
    assert r.status_code == 404 and "confirm_token" not in r.json(), r.json()


def test_r1_d13_stale_reminder_after_jump_is_delivered_as_new(client):
    """R1-D13: after a multi-day time-machine jump, reminders whose time passed long ago are delivered as fresh
    normal-priority inbox messages (speak = the reminder text) with no 'missed' marker."""
    assert call(client, "reminder_set", {"request_id": "r1-rem-0001", "at": "2026-11-19T06:00:00+08:00",
                                         "text": "明早抽血前别吃早饭"})["ok"]
    assert client.post("/api/v1/clock", headers=OPERATOR, json={"advance_days": 5}).is_success
    messages = client.get("/app/v1/inbox?wait=0", headers=DEVICE).json()["messages"]
    stale = [m for m in messages if m["kind"] == "reminder"]
    assert stale
    assert stale[0]["priority"] == "low" and "错过" in stale[0]["speak"] and "错过" in stale[0]["prompt_hint"]


def test_r1_d15_proxy_forwards_confirm_credentials_to_the_model(client, monkeypatch):
    """R1-D15 (hardening): the model proxy is the only path into the model's context, yet it forwards a `cfm_`
    credential unchanged when the app's history carries the injected tool arguments (04-tools: 'the token never
    enters the model's context')."""
    (CONFIG.secrets_dir / "deepseek.key").write_text("sk-test")
    sent = []

    def upstream(request):
        sent.append(request.content.decode())
        return httpx.Response(200, json={"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    monkeypatch.setattr(proxy, "transport", httpx.MockTransport(upstream))
    history = [{"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {
        "name": "booking_submit", "arguments": '{"proposal_id":"prop_0123456789ab","confirm_token":"cfm_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"}'}}]}]
    r = client.post("/v1/chat/completions", headers=DEVICE, json={"model": "deepseek-flash", "messages": history})
    assert r.status_code == 200
    assert "cfm_" not in sent[0]
