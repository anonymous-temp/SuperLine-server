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

from superline import clock, ids, points
from superline.appapi.auth import operator_required as authorized
from superline.hospital import bookings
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
        """WITH recent AS (
               SELECT item_id, raw_json,
                      COALESCE(julianday(json_extract(raw_json, '$.published_at')),
                               julianday(fetched_at)) AS published
               FROM frontier_items
               ORDER BY published DESC, item_id
               LIMIT ?
           )
           SELECT recent.*, (SELECT count(*) FROM frontier_push_meta AS push
                             WHERE push.item_id = recent.item_id) AS pushed
           FROM recent ORDER BY published DESC, item_id""", (limit,),
    ).fetchall()
    items = []
    for row in rows:
        item = json.loads(row["raw_json"])
        items.append({"item_id": row["item_id"], "title": item["title"], "source": item.get("source"),
                      "published_at": item.get("published_at"),
                      "relevant": frontier.population_relevance(item)["relevant"], "pushed": row["pushed"]})
    return response({"items": items})


@authorized
async def trial_catalogue(request):
    from . import prescreen

    current = state()
    rows = []
    for trial in trials_catalogue.all_trials():
        result = prescreen(trial["criteria"])
        sample = result["patients_sample"][:32]
        indexes = np.asarray([current.index(patient) for patient in sample], dtype=np.intp)
        arrays = {key: current.arrays[key][indexes] for key in ("level", "stage", "regimen", "surgery_day")}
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


def latest_facts(current, patient, index):
    rows = current.conn.execute(
        """SELECT * FROM (
               SELECT *, row_number() OVER (PARTITION BY point ORDER BY observed_at DESC, id DESC) AS rank
               FROM facts WHERE patient=? AND status='active'
           ) WHERE rank=1 ORDER BY observed_at DESC, id DESC""", (patient,),
    )
    found = {}
    for row in rows:
        key = row["point"]
        found[key] = {key: row[key] for key in ("id", "patient", "point", "observed_at", "recorded_at",
                                                "source_kind", "source_text", "status", "supersedes")}
        found[key].update(name=points.ALL[key].name if key in points.ALL else key,
                          value=json.loads(row["value_json"]))
    if not current.arrays["live"][index]:
        rows = current.conn.execute(
            """SELECT field, sim_time FROM (
                   SELECT *, row_number() OVER (PARTITION BY field ORDER BY rowid DESC) AS rank
                   FROM transitions WHERE patient=? AND (field GLOB 'point_*' OR field GLOB 'x_*')
               ) WHERE rank=1 ORDER BY sim_time DESC""", (patient,),
        )
        for key, when in rows:
            if key not in points.ALL or key in found and found[key]["observed_at"] >= when:
                continue
            found[key] = {"patient": patient, "point": key, "observed_at": when, "recorded_at": when,
                          "source_kind": "sim", "status": "active", "name": points.ALL[key].name,
                          "value": current.value(index, key)}
    return sorted(found.values(), key=lambda row: row["observed_at"], reverse=True)


async def patient_sections(current, patient, index, *, orbit):
    def drugs(_patient):
        from superline import ledger
        names = {}
        for fact in ledger.facts(patient, "point_2"):
            values = fact["value"]
            for name in values if isinstance(values, list) else [values]:
                names.setdefault(name, fact["observed_at"])
        result = [{"category": "drugs", "name": name, "observed_at": when} for name, when in names.items()]
        if not result:
            result = [{"category": "drugs", "name": name} for name in current.value(index, "point_2")]
        injection = ledger.latest(patient, "x_injection")
        if injection:
            result.append({"category": "drugs", "name": injection["value"], "observed_at": injection["observed_at"]})
        return result

    sections = {}
    missing = []
    sources = {
        "memory": memory.orbit_view if orbit else memory.memory_view,
        "pushes": frontier.foryou_view,
        "trials": trials.orbit_trials if orbit else trials.patient_card_trials,
        "bookings": bookings.list_bookings,
        "drugs": drugs,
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


@authorized
async def patient_card(request):
    current = state()
    patient = request.path_params["id"]
    try:
        index = current.index(patient)
    except ValueError:
        return response({"error": "未找到患者"}, 404)
    person = current.state_of(patient)
    rows = current.conn.execute(
        "SELECT old, new, sim_time FROM transitions WHERE patient=? AND field='level' ORDER BY rowid", (patient,),
    )
    history = []
    for previous, new, when in rows:
        old, level = json.loads(previous), json.loads(new)
        history.append({"sim_time": when, "from": old if old >= 0 else None, "to": level if level >= 0 else None})
    data = {"patient": patient, "state": person, "level_history": history, "latest_facts": latest_facts(current, patient, index),
            "doctor": current.doctor(index), "regimen": {"group": person["regimen"],
                                                         "drugs": person["points"].get("point_2", [])},
            "beacons": current.beacons(index), **await patient_sections(current, patient, index, orbit=False)}
    if patient == ids.ZHOU:
        data["alias"] = "周叔"
    return response(data)


@authorized
async def patient_orbit(request):
    current = state()
    patient = request.path_params["id"]
    try:
        index = current.index(patient)
    except ValueError:
        return response({"error": "未找到患者"}, 404)
    a = current.arrays
    matches = np.flatnonzero((a["stage"] == a["stage"][index]) & (a["level"] == a["level"][index]))
    matches = matches[matches != index]
    if len(matches) > 12:
        scores = layout.mix((matches + index + 1).astype(np.uint32))
        matches = np.sort(matches[np.argpartition(scores, 11)[:12]])
    peers = [{"patient": ids.patient(int(i) + 1), "category": "peers"} for i in matches]
    return response({"patient": patient, "peers": peers,
                     "doctors": [{**current.doctor(index), "category": "doctors"}],
                     **await patient_sections(current, patient, index, orbit=True)})


def routes():
    return [
        Route("/api/v1/stream", stream), Route("/api/v1/snapshot", snapshot),
        Route("/api/v1/layout", get_layout), Route("/api/v1/stars/overview.bin", overview),
        Route("/api/v1/stars/cluster.bin", cluster), Route("/api/v1/doctors/overview.bin", doctors),
        Route("/api/v1/patients/{id}", patient_card), Route("/api/v1/patients/{id}/orbit", patient_orbit),
        Route("/api/v1/patients/{id}/memory", patient_memory), Route("/api/v1/portrait", portrait), Route("/api/v1/attention", attention),
        Route("/api/v1/frontier/recent", frontier_recent), Route("/api/v1/trials/catalogue", trial_catalogue),
    ]
