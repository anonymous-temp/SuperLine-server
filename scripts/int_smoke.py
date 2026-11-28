"""Run the assembled server over loopback HTTP using an isolated home and offline adapters."""
import asyncio
import json
import os
import socket
import struct
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter

import httpx
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
SMOKE_PATIENT_NUMBER = 1
PATIENT = f"P{SMOKE_PATIENT_NUMBER:06d}"
PERSON = "/api/v1/patients/" + PATIENT
DEVICE = {"Authorization": "Bearer smoke-device"}
OPERATOR = {"Cookie": "sl_op=smoke-operator"}


@contextmanager
def step(label):
    start = perf_counter()
    try:
        yield
    except Exception as exc:
        print(f"FAIL {label} ({perf_counter() - start:.3f}s) {type(exc).__name__}: {exc}", flush=True)
        raise
    print(f"PASS {label} ({perf_counter() - start:.3f}s)", flush=True)


def smoke_patient_star(content):
    magic, version, count, stride = struct.unpack_from("<4I", content)
    assert (magic, version, stride) == (0x534C5354, 1, 20) and len(content) == 16 + count * stride
    return next(row for row in struct.iter_unpack("<3fIBBH", content[16:]) if row[3] == SMOKE_PATIENT_NUMBER)


async def walk(client):
    async def rpc(method, params=None):
        r = await client.post("/mcp", headers=DEVICE, json={
            "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
        return r.raise_for_status().json()["result"]

    async def tool(name, args=None, *, error=None):
        r = await rpc("tools/call", {"name": name, "arguments": args or {}})
        data = r["structuredContent"]
        assert data["ok"] == (error is None), (name, data.get("error"))
        if error:
            assert data["error"]["code"] == error
        return data

    async def get(path, headers=OPERATOR):
        return (await client.get(path, headers=headers)).raise_for_status().json()

    with step("healthz"):
        health = await get("/healthz", {})
        assert health["ok"] and health["today"] == "2026-11-18"
    with step("MCP initialize + tools/list"):
        assert (await rpc("initialize"))["capabilities"]["tools"] == {}
        catalogue = (await rpc("tools/list"))["tools"]
        assert catalogue == json.loads((ROOT / "contracts/tools.json").read_text())["tools"]
    with step(f"checkin -> SSE, levels, portrait, star {PATIENT}"):
        before = await get("/api/v1/snapshot")
        assert before["totals"]["patients"] == 20000
        stars = "/api/v1/stars/overview.bin"
        prior_star = smoke_patient_star((await client.get(stars, headers=OPERATOR)).raise_for_status().content)
        checkin = await tool("checkin", {"pads": 8, "request_id": "smoke-checkin"})
        assert checkin["data"]["recorded"]
        async with asyncio.timeout(10), client.stream(
                "GET", f"/api/v1/stream?after={before['seq']}", headers=OPERATOR) as stream:
            stream.raise_for_status()
            async for line in stream.aiter_lines():
                if not line.startswith("data: "):
                    continue
                batch = json.loads(line[6:])
                hit = next((e for e in batch["events"] if e["kind"] == "patient.checkin"
                            and e["actor"]["id"] == PATIENT and e["data"]["point"] == "x_pads"), None)
                if hit:
                    break
            else:
                raise AssertionError("missing patient.checkin")
        assert hit["data"]["observed_at"] == health["today"]
        assert hit["level"] == {"from": prior_star[4] if prior_star[4] < 5 else None, "to": 4}
        assert batch["levels"] != before["levels"] and batch["counts"]["point_639"]["sum"] > 0
        after = await get("/api/v1/portrait")
        assert after["counts"]["point_639"]["sum"] != before["counts"]["point_639"]["sum"]
        star = smoke_patient_star((await client.get(stars, headers=OPERATOR)).raise_for_status().content)
        assert star[4] == 4 and star[:3] != prior_star[:3]
        delta = next(row["sum"] for row in hit["counts"] if row["point"] == "point_639")
        print(f"  SSE {PATIENT}: level {prior_star[4]} -> {star[4]}, point_639 sum delta {delta:+g}")
    with step("booking_propose + submit without token"):
        proposal = await tool("booking_propose", {"request_id": "smoke-propose", "items": [
            {"service": "lab", "date": "2026-11-19", "time": "07:30"}]})
        ref = proposal["data"]["proposal_id"]
        submit = {"request_id": "smoke-submit", "proposal_id": ref}
        await tool("booking_submit", submit, error="confirm_required")
    with step("app confirm + booking_submit"):
        r = await client.post("/app/v1/confirm", headers=DEVICE, json={"kind": "proposal", "ref": ref, "decision": "confirm"})
        booking = (await tool("booking_submit", {**submit, "confirm_token": r.raise_for_status().json()["confirm_token"]}))
        booking_id = booking["data"]["booking_ids"][0]
    with step("clock +2 days -> lab ledger, inbox and card"):
        r = await client.post("/api/v1/clock", headers=OPERATOR, json={"advance_days": 2})
        assert r.raise_for_status().json()["today"] == "2026-11-20"
        async with asyncio.timeout(15):
            while True:
                messages = (await get("/app/v1/inbox?wait=0", DEVICE))["messages"]
                if card := next((m["card"] for m in messages if m["kind"] == "lab_result"), None):
                    break
                await asyncio.sleep(.1)
        facts = (await tool("ledger_query", {"point": "x_tpsa", "since": "2026-11-19"}))["data"]["facts"]
        assert any(f["source_kind"] == "sim_hospital" for f in facts)
        assert (await get("/app/v1/cards/" + card, DEVICE))["type"] == "lab.diff"
    with step("forecast -> recovery chart"):
        result = await tool("forecast")
        chart = await get("/app/v1/cards/" + result["card"], DEVICE)
        assert result["data"]["estimate"] and chart["data"]["note"] == "病程推演" and chart["data"]["current"]["p50"]
        raw = await client.post("/wm/v1/predict", json={"patient": PATIENT, "weeks": 16, "n": 1000}, headers=OPERATOR)
        prediction = raw.raise_for_status().json()
        assert prediction["model"]["estimate"] and prediction["quantiles"]["p50"] == chart["data"]["current"]["p50"]
    with step("mem_remember + mem_list"):
        receipt = (await tool("mem_remember", {"text": "我喜欢清晨散步", "category": "habit",
                                            "request_id": "smoke-memory"}))["data"]
        assert receipt["status"] == "remembered"
        habits = (await tool("mem_list"))["data"]["groups"]["habit"]
        line = next(x["line_id"] for x in habits if x["text"] == x["original"] == "我喜欢清晨散步")
    with step("news_for_me -> push.news card and inbox"):
        from superline.integrations import frontier

        await frontier.push_cycle(PATIENT)
        async with asyncio.timeout(15):
            while not (items := [item for item in (await tool("news_for_me"))["data"]["items"] if item.get("card")]):
                await asyncio.sleep(.1)
        news_card = items[0]["card"]
        assert (await get("/app/v1/cards/" + news_card, DEVICE))["type"] == "push.news"
        assert any(m["kind"] == "news" and m["card"] == news_card for m in (await get("/app/v1/inbox?wait=0", DEVICE))["messages"])
    with step("trial_prescreen"):
        trials = (await tool("trial_prescreen"))["data"]
        assert trials["trials"] and sum(trials["counts"].values()) == trials["total_trials"]
    with step("layout + overview.bin magic"):
        layout = await get("/api/v1/layout")
        assert layout["trial_stars"] and sum(c["count"] for c in layout["clusters"]) == 20000
        smoke_patient_star((await client.get(stars, headers=OPERATOR)).raise_for_status().content)
    with step("patient card + orbit"):
        person, orbit = await get(PERSON), await get(PERSON + "/orbit")
        for view in (person, orbit):
            assert not view["unavailable"] and view["drugs"] and view["pushes"] and view["trials"]
            assert any(b["id"] == booking_id for b in view["bookings"])
        assert any(x["line_id"] == line for x in person["memory"]["groups"]["habit"])
        assert any(x["line_id"] == line for x in orbit["memory"])
        assert any(f["point"] == "x_pads" and f["value"] == 8 for f in person["latest_facts"])
        assert any(move["to"] == 4 for move in person["level_history"])
        assert orbit["doctors"] and len(orbit["peers"]) <= 12
    with step("/v1/models device auth"):
        assert (await client.get("/v1/models")).status_code == 401
        assert (await get("/v1/models", DEVICE))["data"]


async def run(home):
    credentials = home / "test-credentials"
    credentials.mkdir()
    (credentials / "devices.json").write_text(json.dumps({"smoke-device": PATIENT}))
    (credentials / "operator.token").write_text("smoke-operator")
    os.environ.update(SUPERLINE_HOME=str(home), SUPERLINE_SECRETS_DIR=str(credentials),
                      SUPERLINE_MEMORY="fake", SUPERLINE_FRONTIER="fake", SUPERLINE_MATCHING="fake",
                      SUPERLINE_POP_N="20000", SUPERLINE_DOC_N="15000", SUPERLINE_DETAIL_N="1000",
                      SUPERLINE_ENGINE="1", SUPERLINE_SEED="20261118", SUPERLINE_START="2026-11-18T08:00:00+08:00")
    from superline import clock, profile
    from superline.app import create_app
    profile.put(PATIENT, "simulated_hospital", True, "smoke")
    clock.real.now = clock.now
    from superline.integrations import frontier
    sys.path.insert(0, str(ROOT))
    from tests.c2_frontier_test_support import deepseek_transport
    frontier.set_llm_transport(deepseek_transport())
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(create_app(), lifespan="on", log_level="error", access_log=False))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            with step("full app lifespan + engine"):
                async with asyncio.timeout(45):
                    while not server.started:
                        if task.done():
                            await task
                            raise RuntimeError("server startup failed")
                        await asyncio.sleep(.02)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{sock.getsockname()[1]}", trust_env=False, timeout=45) as client:
                await walk(client)
        finally:
            server.should_exit = True
            await task
            frontier.set_llm_transport(None)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".int-smoke-") as tmp:
        asyncio.run(run(Path(tmp)))
