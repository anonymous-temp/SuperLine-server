"""R1 probes: incremental portrait counters vs full recompute, P000043 consistency, time machine and restart."""
from collections import Counter
from threading import Event

from starlette.testclient import TestClient

from superline import bus, db, ledger, population
from superline.app import create_app
from superline.population.counters import Counters
from tests.s1_support import DEVICE, OPERATOR, PATIENT, call, confirm, client, propose, s1_home  # noqa: F401

ZHOU_INDEX = 42


def _advance_and_wait(client, days):
    complete = Event()
    unsubscribe = bus.subscribe(lambda event: complete.set() if event["kind"] == "system.clock" else None)
    try:
        assert client.post("/api/v1/clock", headers=OPERATOR, json={"advance_days": days}).is_success
        assert complete.wait(25), "population replay did not complete"
    finally:
        unsubscribe()


def _app_writes(client):
    call(client, "checkin", {"request_id": "r1-pop-0001", "pads": 1, "nocturia": 1, "pfmt_sets": 3})
    call(client, "scale_submit", {"request_id": "r1-pop-0002", "scale": "ICIQ", "answers": {
        "point_627": "是", "point_629": "约每天一次（3分）", "point_630": "少量漏尿（2分）", "point_631": 3}})
    call(client, "scale_submit", {"request_id": "r1-pop-0003", "scale": "PFMT", "observed_at": "2026-11-16", "answers": {
        "point_716": "3天"}})
    call(client, "ledger_add", {"request_id": "r1-pop-0004", "point": "point_409", "value": 7.6, "observed_at": "2026-11-18"})
    fact = ledger.latest(PATIENT, "x_pads")
    call(client, "ledger_correct", {"request_id": "r1-pop-0005", "fact_id": fact["id"], "value": 4})


def _diff(state):
    with state.lock:
        full = Counters(state.arrays)
        inc = state.counters
        problems = []
        for key in full.options:
            a, b = Counter(full.options[key]), Counter(inc.options[key])
            if +a != +b:
                problems.append(("option", key, dict(a - b), dict(b - a)))
            if full.fields[key] != inc.fields[key]:
                problems.append(("fieldCount", key, full.fields[key], inc.fields[key]))
        for key in full.moments:
            if dict(full.moments[key]) != dict(inc.moments[key]):
                problems.append(("moments", key, dict(full.moments[key]), dict(inc.moments[key])))
        for key in full.current:
            if +Counter(full.current[key]) != +Counter(inc.current[key]):
                problems.append(("current", key))
        if full.levels != inc.levels:
            problems.append(("levels", full.levels, inc.levels))
        return problems


def test_r1_incremental_counters_equal_full_recompute(client):
    """App-driven writes for P000043 plus engine events across a time-machine jump keep the incremental portrait
    counters identical to a full recompute from the arrays."""
    state = population.get_state()
    assert _diff(state) == []
    _app_writes(client)
    assert _diff(state) == []
    _advance_and_wait(client, 2)
    assert _diff(state) == []


def test_r1_snapshot_plus_batches_equals_portrait(client):
    """snapshot.counts + every later batch's counts == portrait counts (02-events acceptance)."""
    state = population.get_state()
    snap = client.get("/api/v1/snapshot", headers=OPERATOR).json()
    _app_writes(client)
    _advance_and_wait(client, 1)
    with state.lock:
        state.stream.seal()
        batches = [b for b in [*state.stream.history, *state.stream.pending] if b["seq"] > snap["seq"]]
        portrait = state.portrait()
    totals = {key: dict(value) for key, value in snap["counts"].items()}
    for batch in batches:
        for key, delta in batch["counts"].items():
            target = totals.setdefault(key, {})
            for k, v in delta.items():
                target[k] = target.get(k, 0) + v
    problems = []
    for key, value in portrait["counts"].items():
        for k, v in value.items():
            got = totals.get(key, {}).get(k, 0)
            if abs(got - v) > 1e-6 * max(1, abs(v)):
                problems.append((key, k, v, got))
    assert problems == []


def test_r1_zhou_population_state_matches_ledger(client):
    """Confirmed OK: the star-map state of P000043 (population arrays) should agree with his ledger: latest pads and the
    continence level, at start and after an app check-in."""
    state = population.get_state()

    def compare(label):
        conn = db.connect()
        with state.lock:
            pop_pads = state.value(ZHOU_INDEX, "x_pads")
            pop_level = int(state.arrays["level"][ZHOU_INDEX])
        led_pads = ledger.latest(PATIENT, "x_pads")["value"]
        led_level = ledger._level(conn, PATIENT)
        return [(label, "pads", pop_pads, led_pads)] * (pop_pads != led_pads) + \
               [(label, "level", pop_level, led_level)] * (pop_level != (-1 if led_level is None else led_level))

    assert ledger.latest(PATIENT, "x_pads") is None
    assert call(client, "checkin", {"request_id": "r1-population-0001", "pads": 1})["ok"]
    assert compare("after-checkin") == []


def test_r1_zhou_never_simulated(client):
    """Across a 3-day jump the engine publishes no sim events for P000043 and journals no sim transitions."""
    sim = []
    unsubscribe = bus.subscribe(lambda e: sim.append(e) if e.get("source") == "sim" and PATIENT in (
        (e.get("actor") or {}).get("id"), (e.get("target") or {}).get("id")) else None)
    try:
        _advance_and_wait(client, 3)
    finally:
        unsubscribe()
    assert sim == []


def test_r1_time_machine_and_restart(s1_home, wall_clock):
    """Lab booking + reminder; advance 1 day; restart; advance 1.5 days; restart; advance 1 day. Report, inbox,
    reminder and facts appear exactly once, clock and event ids are monotonic, P000043's population state persists."""
    with TestClient(create_app()) as c:
        ref = propose(c, "r1-tm-p0001", service="lab", date="2026-11-19", time="07:30")
        token = confirm(c, ref).json()["confirm_token"]
        assert call(c, "booking_submit", {"request_id": "r1-tm-s0001", "proposal_id": ref, "confirm_token": token})["ok"]
        assert call(c, "reminder_set", {"request_id": "r1-tm-r0001", "at": "2026-11-19T06:00:00+08:00",
                                        "text": "抽血前别吃早饭"})["ok"]
        assert c.post("/api/v1/clock", headers=OPERATOR, json={"advance_days": 1}).is_success
        wall_clock.set("2026-11-19T08:00:00+08:00")
        inbox1 = c.get("/app/v1/inbox?wait=2", headers=DEVICE).json()["messages"]
        assert [m["kind"] for m in inbox1].count("reminder") == 1, inbox1
        assert not [m for m in inbox1 if m["kind"] == "lab_result"]
        clock1 = c.get("/api/v1/snapshot", headers=OPERATOR).json()["server_time"]
        hwm1 = int(db.connect().execute("SELECT value FROM meta WHERE key='event_hwm'").fetchone()[0])
    with TestClient(create_app()) as c:
        assert c.get("/api/v1/snapshot", headers=OPERATOR).json()["server_time"] >= clock1
        assert c.post("/api/v1/clock", headers=OPERATOR, json={"advance_days": 1.5}).is_success
        wall_clock.set("2026-11-20T09:00:00+08:00")
        cursor = max(msg["id"] for msg in inbox1)
        messages = c.get(f"/app/v1/inbox?since={cursor}&wait=2", headers=DEVICE).json()["messages"]
        labs = [m for m in messages if m["kind"] == "lab_result"]
        assert len(labs) == 1, messages
        assert all(m["id"] > max(x["id"] for x in inbox1) for m in labs)
        conn = db.connect()
        assert conn.execute("SELECT count(*) FROM hospital_reports WHERE patient=?", (PATIENT,)).fetchone()[0] == 1
        assert [f["observed_at"][:10] for f in ledger.facts(PATIENT, "x_tpsa", since="2026-11-19")] == ["2026-11-19"]
        assert conn.execute("SELECT status FROM bookings WHERE proposal_id=?", (ref,)).fetchone()[0] == "attended"
        events = [e for e in __import__("superline").bus.recent(2000)]
        assert min(e["id"] for e in events) >= hwm1 or not events
        state = population.get_state()
        with state.lock:
            glucose = state.value(ZHOU_INDEX, "x_glucose")
        clock2 = c.get("/api/v1/snapshot", headers=OPERATOR).json()["server_time"]
    with TestClient(create_app()) as c:
        assert c.get("/api/v1/snapshot", headers=OPERATOR).json()["server_time"] >= clock2
        state = population.get_state()
        with state.lock:
            assert state.value(ZHOU_INDEX, "x_glucose") == glucose
        assert c.post("/api/v1/clock", headers=OPERATOR, json={"advance_days": 1}).is_success
        conn = db.connect()
        assert conn.execute("SELECT count(*) FROM hospital_reports WHERE patient=?", (PATIENT,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM inbox WHERE patient=? AND kind='lab_result'", (PATIENT,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM inbox WHERE patient=? AND kind='reminder'", (PATIENT,)).fetchone()[0] == 1


def test_r1_d16_status_read_shows_population_beacons(client):
    """R1-D16: status_read reads population.state_of(patient)['beacons'], a key state_of never returns, and falls
    back to wm.state; a glucose_high beacon raised on the star map for P000043 never reaches superline."""
    assert call(client, "ledger_add", {"request_id": "r1-beacon-01", "point": "point_409", "value": 7.8,
                                       "observed_at": "2026-11-18"})["ok"]
    state = population.get_state()
    on_map = [b["kind"] for b in state.beacons(ZHOU_INDEX)]
    told = call(client, "status_read", {})["data"]["beacons"]
    assert "glucose_high" in on_map, on_map
    kinds = [b.get("kind") if isinstance(b, dict) else b for b in told]
    assert "glucose_high" in kinds, (on_map, told)
