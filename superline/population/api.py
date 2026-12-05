"""Operator-only population endpoints."""
import asyncio
import inspect
import json
import logging
import sqlite3
from time import monotonic

import numpy as np
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from superline import clock, ids, ledger, points, profile, wm
from superline.appapi.auth import operator_required as authorized
from superline.hospital import bookings, capacity, care_team
from superline.integrations import frontier, trials_catalogue
from superline.integrations.base import Unavailable
from superline.integrations.memory import MemoryRejected
from superline.tools import memory, trials
from . import layout
from .stream import INTERVAL


def response(data, status=200):
    now = clock.iso()
    return JSONResponse({**data, "server_time": now, "today": now[:10]}, status_code=status)


def state():
    from . import get_state
    return get_state()


def _sse(kind, data, seq=None):
    event = f"event: {kind}\n"
    if seq is not None:
        event += f"id: {seq}\n"
    return event + f"data: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"


@authorized
async def stream(request):
    current = state().stream
    last = request.headers.get("Last-Event-ID", request.query_params.get("after"))
    if last is None:
        cursor = current.released
    else:
        try:
            cursor = int(last)
        except ValueError:
            cursor = -1

    async def frames():
        nonlocal cursor
        heartbeat = monotonic() + 5
        while True:
            batches = current.after(cursor)
            if batches is None:
                now = clock.iso()
                yield _sse("reset", {"seq": current.seq, "server_time": now, "today": now[:10]})
                return
            if batches:
                for batch in batches:
                    cursor = batch["seq"]
                    yield _sse("batch", batch, cursor)
                    heartbeat = monotonic() + 5
                    await asyncio.sleep(INTERVAL)
                continue
            now = monotonic()
            if now >= heartbeat:
                yield ": heartbeat\n\n"
                heartbeat = now + 5
            await asyncio.sleep(min(INTERVAL, max(0, heartbeat - now)))

    return StreamingResponse(frames(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@authorized
async def snapshot(request):
    return JSONResponse(state().snapshot())


@authorized
async def portrait(request):
    return JSONResponse(state().portrait())


@authorized
async def attention(request):
    return response({"beacons": state().beacons(limit=200)})


@authorized
async def frontier_recent(request):
    try:
        limit = int(request.query_params.get("limit", 8))
        if not 1 <= limit <= 50:
            raise ValueError
    except ValueError:
        return response({"error": "条目数须在 1 到 50 之间"}, 400)
    rows = state().conn.execute(
        """SELECT item.raw_json, (SELECT count(*) FROM frontier_push_meta AS push
                                 WHERE push.item_id = item.item_id) AS pushed
           FROM frontier_items AS item
           ORDER BY COALESCE(julianday(json_extract(item.raw_json, '$.published_at')),
                             julianday(item.fetched_at)) DESC, item.item_id""",
    )
    stored = [{**json.loads(row["raw_json"]), "pushed": row["pushed"]} for row in rows]
    items = [{"item_id": item["item_id"], "title": item["title"], "source": item.get("source"),
              "published_at": item.get("published_at"), "relevant": relevant, "pushed": item["pushed"]}
             for item, relevant in frontier.ranked_population_items(stored, limit)]
    return response({"items": items})


@authorized
async def trial_catalogue(request):
    current = state()
    rows = []
    for trial in trials_catalogue.all_trials():
        result = trials_catalogue.prescreen_population(trial["trial_id"], publish=False)
        sample = result["patients_sample"][:32]
        indexes = np.asarray([current.index(patient) for patient in sample], dtype=np.intp)
        arrays = {key: current.arrays[key][indexes]
                  for key in ("level", "stage", "regimen", "surgery_day", "disease", "dstate")}
        rows.append({"trial_id": trial["trial_id"], "title": trial["title_zh"],
                     "eligible": result["eligible"], "uncertain": result["uncertain"],
                     "patients_sample": sample,
                     "sample_groups": {mode: layout.groups(arrays, mode).tolist()
                                       for mode in layout.MODES if mode != "doctors"}})
    return response({"trials": rows})


def mode_of(request):
    return request.query_params.get("mode", "level")


@authorized
async def get_layout(request):
    mode = mode_of(request)
    if mode not in layout.MODES or mode == "doctors":
        return response({"error": "分组方式无效"}, 400)
    return response(layout.layout(state(), mode))


def binary_response(body, extra=None):
    stamp = clock.iso()
    return Response(body, media_type="application/octet-stream",
                    headers={"X-Server-Time": stamp, "X-Today": stamp[:10], **(extra or {})})


@authorized
async def overview(request):
    mode = mode_of(request)
    if mode not in layout.MODES or mode == "doctors":
        return response({"error": "分组方式无效"}, 400)
    return binary_response(layout.binary(state(), mode, None))


@authorized
async def cluster(request):
    mode = mode_of(request)
    if mode not in layout.MODES or mode == "doctors":
        return response({"error": "分组方式无效"}, 400)
    try:
        group = int(request.query_params["group"])
        offset = int(request.query_params.get("offset", 0))
        if not 0 <= group < len(layout.MODES[mode]) or offset < 0:
            raise ValueError
    except (KeyError, ValueError):
        return response({"error": "簇编号或偏移量无效"}, 400)
    current = state()
    count = np.count_nonzero(layout.groups(current.arrays, mode) == group)
    next_offset = offset + layout.CLUSTER_LIMIT
    headers = {"X-Total-Count": str(count)}
    if next_offset < count:
        headers["X-Next-Offset"] = str(next_offset)
    return binary_response(layout.binary(current, mode, group, offset), headers)


@authorized
async def doctors(request):
    return binary_response(layout.binary(state(), "doctors", None))


def latest_facts(current, patient, index, spec):
    # A marker-based cohort generates its own points rather than the portrait cohort's history.
    own_points = None
    if spec and spec.kind == "markov_marker":
        markers = spec.model["marker_points"]
        own_points = {"x_age", markers["primary"], *markers["secondary"]}
        own_points.update(row["point"] for row in spec.population.get("events", ()) if "point" in row)

    rows = current.conn.execute(
        """SELECT * FROM (
               SELECT *, row_number() OVER (PARTITION BY point ORDER BY observed_at DESC, id DESC) AS rank
               FROM facts WHERE patient=? AND status='active'
           ) WHERE rank=1 ORDER BY observed_at DESC, id DESC""", (patient,),
    )
    found = {}
    for row in rows:
        key = row["point"]
        if own_points is not None and row["source_kind"] == "sim" and key not in own_points:
            continue
        found[key] = {key: row[key] for key in ("id", "patient", "point", "observed_at", "observed_precision",
                                                "recorded_at", "source_kind", "source_text", "status", "supersedes")}
        found[key].update(name=points.ALL[key].name if key in points.ALL else key,
                          value=json.loads(row["value_json"]))
        if label := ledger.SOURCE_LABELS.get(row["source_kind"]):
            found[key]["source_label"] = label
    if not current.arrays["live"][index]:
        rows = current.conn.execute(
            """SELECT field, sim_time FROM (
                   SELECT *, row_number() OVER (PARTITION BY field ORDER BY rowid DESC) AS rank
                   FROM transitions WHERE patient=? AND (field GLOB 'point_*' OR field GLOB 'x_*')
               ) WHERE rank=1 ORDER BY sim_time DESC""", (patient,),
        )
        for key, when in rows:
            if (key not in points.ALL or (own_points is not None and key not in own_points)
                    or (key in found and found[key]["observed_at"] >= when)):
                continue
            found[key] = {"patient": patient, "point": key, "observed_at": when, "recorded_at": when,
                          "source_kind": "sim", "status": "active", "name": points.ALL[key].name,
                          "value": current.value(index, key)}
    return sorted(found.values(), key=lambda row: row["observed_at"], reverse=True)


def patient_drugs(patient, person, spec):
    synthetic = not person["live"]
    portrait = bool(spec and spec.population.get("portrait"))
    if synthetic and not portrait:
        # The portrait's drug vocabulary does not belong to other synthetic cohorts.
        return [{"category": "drugs", "name": row["name"], "from": "disease"}
                for row in spec.raw.get("regimen", ())] if spec else []

    names = {}
    for fact in ledger.facts(patient, until=wm.model_time(patient).isoformat(), group="drugs"):
        if fact["point"] not in {"point_2", "x_injection"} or (not synthetic and fact["source_kind"] == "sim"):
            continue
        values = fact["value"]
        for name in values if isinstance(values, list) else [values]:
            names.setdefault(name, ledger.display_observed(fact))
    if not synthetic:
        # The regimen the person stated with condition_record names any drug, not only the cohort's vocabulary.
        condition = profile.get(patient).get("condition") or {}
        if regimen := (condition.get("regimen") or "").strip():
            names.setdefault(regimen, condition.get("started_on"))
    if names:
        return [{"category": "drugs", "name": name, "observed_at": when} for name, when in names.items()]
    if synthetic:
        values = person["points"].get("point_2") or []
        return [{"category": "drugs", "name": name} for name in (values if isinstance(values, list) else [values])]
    return []


async def patient_sections(patient, person, spec, *, orbit):
    sections = {}
    missing = []
    def own_trials(subject):
        load = trials.orbit_trials if orbit else trials.patient_card_trials
        return load(subject, disease=spec.id if spec else None)

    sources = {
        "memory": memory.orbit_view if orbit else memory.memory_view,
        "pushes": frontier.foryou_view,
        "trials": own_trials,
        "bookings": bookings.list_bookings,
        "drugs": lambda subject: patient_drugs(subject, person, spec),
    }
    for field, load in sources.items():
        try:
            value = load(patient)
            if inspect.isawaitable(value):
                value = await value
            if orbit and field == "memory":
                value = value["lines"]
            if orbit and field in {"bookings", "pushes"}:
                value = [{**entry, "category": field} for entry in value]
            sections[field] = value
        except (Unavailable, MemoryRejected, sqlite3.Error, OSError):
            logging.getLogger(__name__).warning("patient section unavailable: %s", field)
            sections[field] = []
            missing.append(field)
    return {**sections, "unavailable": bool(missing), "unavailable_fields": missing}


@authorized
async def patient_memory(request):
    patient = request.path_params["id"]
    try:
        state().index(patient)
    except ValueError:
        return response({"error": "未找到患者"}, 404)
    try:
        return response(await memory.memory_view(patient))
    except (MemoryRejected, Unavailable):
        return response({"memory": [], "unavailable": True}, 503)


def _doctor(current, patient, index):
    _, doctor, _ = care_team.select(patient)
    if doctor:
        spec = capacity.DOCTORS[doctor]
        return {"id": doctor, "name": spec["name"], "dept": capacity.DEPARTMENTS[spec["department"]]["name"],
                "title": spec["title"]}
    if index is not None and not profile.value(patient, "forecast_spec"):
        return current.doctor(index)
    return None


def _known(current, patient):
    index = current.index_or_none(patient)
    if index is None and patient not in current.placed:
        current.place(patient)
    if index is None and patient not in current.placed:
        return None, False
    return index, True


@authorized
async def patient_card(request):
    current = state()
    patient = request.path_params["id"]
    if not ids.PATIENT_RE.match(patient):
        return response({"error": "未找到患者"}, 404)
    index, found = _known(current, patient)
    if not found:
        return response({"error": "未找到患者"}, 404)
    person = current.state_of(patient)
    spec, inputs = wm.inputs_for(patient, wm.model_time(patient))
    person["groups"] = layout.patient_groups(current, patient)
    rows = current.conn.execute(
        "SELECT old, new, sim_time FROM transitions WHERE patient=? AND field=? ORDER BY rowid",
        (patient, spec.state_field if spec else None),
    )
    history = []
    for previous, new, when in rows:
        old, level = json.loads(previous), json.loads(new)
        history.append({"sim_time": when, "from": old if old >= 0 else None, "to": level if level >= 0 else None})
    facts = latest_facts(current, patient, index, spec) if index is not None else latest_facts_ledger(patient)
    start = inputs.start if inputs is not None else {}
    metrics = {"state": start.get("level") if inputs is not None and inputs.known else None,
               "weeks": round(inputs.week, 1) if inputs is not None and inputs.week is not None else None,
               "outcome": start.get("value")}
    sections = await patient_sections(patient, person, spec, orbit=False)
    drugs = [row["name"] for row in sections["drugs"]]
    data = {"patient": patient, "state": person, "disease": spec.public if spec else None, "level_history": history,
            "forecast_metrics": metrics,
            "latest_facts": facts, "doctor": _doctor(current, patient, index),
            "regimen": {"group": person["regimen"], "drugs": drugs},
            "beacons": current.beacons(index) if index is not None else [],
            **sections}
    return response(data)


def latest_facts_ledger(patient):
    from .. import ledger

    seen, result = set(), []
    for fact in ledger.facts(patient):
        if fact["point"] in seen:
            continue
        seen.add(fact["point"])
        point = points.ALL.get(fact["point"])
        result.append({**fact, "name": point.name if point else fact["point"]})
    return sorted(result, key=lambda row: row["observed_at"], reverse=True)


@authorized
async def patient_orbit(request):
    current = state()
    patient = request.path_params["id"]
    if not ids.PATIENT_RE.match(patient):
        return response({"error": "未找到患者"}, 404)
    index, found = _known(current, patient)
    if not found:
        return response({"error": "未找到患者"}, 404)
    # The orbit's peers are the world model's 同伴 answer, so the star map lights the same people.
    try:
        result = await asyncio.to_thread(wm.peers, {"patient": patient, "k": 12})
        peers = [{"patient": row["patient"], "category": "peers", "similarity": row["similarity"],
                  **({"explain": row["explain"]} if "explain" in row else {})} for row in result["peers"][:12]]
    except wm.RequestError:
        peers = []
    doctor = _doctor(current, patient, index)
    person = current.state_of(patient)
    spec = wm.disease_of(patient)
    return response({"patient": patient, "peers": peers,
                     "doctors": [{**doctor, "category": "doctors"}] if doctor else [],
                     **await patient_sections(patient, person, spec, orbit=True)})


@authorized
async def tour(request):
    """The seven motions for one patient, built from his disease spec, his ledger and the population."""
    from . import tour as tours

    patient = request.query_params.get("patient", "")
    if not ids.PATIENT_RE.match(patient):
        return response({"error": "患者编号不正确"}, 400)
    script = await asyncio.to_thread(tours.build, state(), patient)
    if script is None:
        return response({"error": "记录里还没有能推演的数据"}, 404)
    return response(script)


def routes():
    return [
        Route("/api/v1/stream", stream), Route("/api/v1/snapshot", snapshot),
        Route("/api/v1/layout", get_layout), Route("/api/v1/stars/overview.bin", overview),
        Route("/api/v1/stars/cluster.bin", cluster), Route("/api/v1/doctors/overview.bin", doctors),
        Route("/api/v1/patients/{id}", patient_card), Route("/api/v1/patients/{id}/orbit", patient_orbit),
        Route("/api/v1/patients/{id}/memory", patient_memory), Route("/api/v1/portrait", portrait), Route("/api/v1/attention", attention),
        Route("/api/v1/frontier/recent", frontier_recent), Route("/api/v1/trials/catalogue", trial_catalogue),
        Route("/api/v1/tour", tour),
    ]
