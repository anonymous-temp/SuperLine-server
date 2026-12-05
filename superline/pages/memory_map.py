"""记忆星环: one patient's memory as a ring, in the memory capsule's MapNode / MapEdge shape.

    GET /m/ring                      the page (web/line/memory/)
    GET /m/api/memory-map            the document
    GET /m/api/memory-map/stream     "something of yours changed" (SSE, from the event bus)

A patient's page token reads that patient only. The operator cookie may name a patient with `?patient=`.
Every query is scoped by the one patient id resolved here, so two patients never share a node.

The document is derived when read. Memory lines come from the memory integration's mirror (`tools.memory`),
the rest from the ledger, bookings, report cards, stored trial reviews and the tool log. Nothing is inferred
from the wording of a line: every relation is a stored id (`supersedes`, `source_ref`, `old_line_id`, a
booking's doctor id) or the exact source label a writer stored. Words and categories are data
(`memory_ring.json`).
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

from .. import auth, bus, clock, db, ids, ledger, points
from ..appapi.auth import PRIVATE, with_operator_cookie
from ..config import ROOT
from ..hospital import bookings, capacity
from ..integrations import trials_catalogue
from ..integrations.matching import JobStore
from .. import profile
from ..tools import memory, memory_items

log = logging.getLogger("superline.pages.memory_map")
SPEC = json.loads(Path(__file__).with_name("memory_ring.json").read_text(encoding="utf-8"))
PAGE = ROOT / "web" / "line" / "memory" / "index.html"
HEARTBEAT_S = 15.0
FRESH_DAYS = 120
LABEL_CHARS = 60
RECALL_TOOLS = {"mem_open": "recallAll", "mem_list": "recallAll", "mem_recall": "recallSome"}


# --------------------------------------------------------------------------- who is looking

def viewer(request: Request) -> tuple[str | None, bool]:
    """(patient, operator). Only the operator may name a patient; a page token is its own patient."""
    wanted = request.query_params.get("patient")
    if wanted and auth.operator_ok(request) and ids.PATIENT_RE.fullmatch(wanted):
        return wanted, True
    return auth.page_patient(request), False


def _refused(page=False):
    if page:
        return HTMLResponse(
            "<!doctype html><html lang='zh-CN'><meta charset='utf-8'><title>页面过期了</title>"
            "<body style='font:20px/1.7 sans-serif;padding:32px'>页面过期了，回 SuperLine 再点开。</body></html>",
            status_code=401, headers=PRIVATE)
    return JSONResponse({"ok": False, "error": {"code": "unauthorized", "message": "页面过期了。"}},
                        status_code=401, headers=PRIVATE)


def _keep_credential(request, response, operator):
    if operator:
        return with_operator_cookie(request, response, bool(request.query_params.get("k")))
    if (token := request.query_params.get("t")) and auth.page_patient(request):
        response.set_cookie("sl_page", token, max_age=auth.PAGE_TTL_S, path="/m", httponly=True,
                            secure=request.url.scheme == "https", samesite="lax")
    return response


# --------------------------------------------------------------------------- helpers

def _when(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=clock.TZ)


def _iso(value: str | None) -> str | None:
    parsed = _when(value)
    return parsed.astimezone(clock.TZ).isoformat(timespec="seconds") if parsed else None


def _fresh(at: str | None, now: datetime) -> float:
    parsed = _when(at)
    if parsed is None:
        return 0.6
    age = max(0.0, (now - parsed).total_seconds() / 86400)
    return round(max(0.2, 1.0 - age / FRESH_DAYS), 3)


def _short(text: str, limit: int = LABEL_CHARS) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _value_text(fact: dict) -> str:
    value = fact["value"]
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        return f"{value:g}"
    if isinstance(value, list):
        return "、".join(str(item) for item in value)
    return str(value)


def _fact_label(fact: dict) -> str:
    info = points.ALL.get(fact["point"])
    unit = info.unit if info and isinstance(fact["value"], (int, float)) else ""
    text = _value_text(fact)
    if info and info.kind == "text":
        return _short(f"{fact['name']}：{text}")
    return _short(f"{fact['name']} {text}{' ' + unit if unit else ''}")


def _segment_of_point(point: str) -> str:
    info = points.ALL.get(point)
    if point in ledger.LAB_POINTS:
        return "labs"
    return SPEC["pointGroups"].get(info.group if info else "", SPEC["otherPoints"])


def _digest(*parts) -> str:
    return sha256("\x1f".join(str(part) for part in parts).encode()).hexdigest()[:16]


class _Map:
    """The document being built: nodes by id, edges once each, events."""

    def __init__(self):
        self.nodes: dict[str, dict] = {}
        self.edges: dict[tuple[str, str, str], dict] = {}
        self.events: list[dict] = []
        self.missing: list[str] = []

    def node(self, node_id, type_, group, label, *, at=None, weight=0.6, state="current", **extra):
        found = self.nodes.get(node_id)
        if found is None:
            found = self.nodes[node_id] = {"id": node_id, "type": type_, "group": group, "label": label,
                                           "at": at, "weight": weight, "state": state, **extra}
        return found

    def edge(self, from_, to, type_):
        if from_ != to:
            self.edges.setdefault((from_, to, type_), {"id": f"{type_}:{from_}>{to}", "from": from_, "to": to, "type": type_})

    def event(self, change, ref, at, text, group=None, key=None):
        if at:
            self.events.append({"id": key or f"{change}:{ref}", "at": at, "change": change, "ref": ref, "text": text,
                                **({"group": group} if group else {})})

    def source(self, name, build):
        """One source that fails is named in `missing`; the rest of the ring still draws."""
        try:
            build()
        except Exception:
            log.exception("memory map source %s unavailable", name)
            self.missing.append(name)


# --------------------------------------------------------------------------- the sources

def _add_ledger(doc: _Map, patient: str, now: datetime) -> None:
    rows = ledger.facts(patient, status=None)
    bookings = {row[0] for row in db.connect().execute("SELECT id FROM bookings WHERE patient=?", (patient,))}
    hospitals = _report_hospitals(patient)
    dated_points = {(row["point"], ledger.display_observed(row)[:10]) for row in rows}
    kept = []
    for row in rows:
        primary = SPEC["mirrorPoints"].get(row["point"])
        if primary and (primary, ledger.display_observed(row)[:10]) in dated_points:
            continue
        if row["point"] == "x_booking" and row["source_ref"] in bookings:
            continue
        kept.append(row)
    latest = set()
    by_id = {row["id"]: row for row in rows}
    for row in kept:  # newest observation first
        node_id = f"fact:{row['id']}"
        group = _segment_of_point(row["point"])
        current = row["status"] == "active"
        newest = current and row["point"] not in latest
        if current:
            latest.add(row["point"])
        recorded = _iso(row["recorded_at"])
        doc.node(node_id, "reference", group, _fact_label(row), at=_iso(row["observed_at"]),
                 weight=0.95 if newest else 0.4, state="current" if current else "replaced",
                 subtype=row["point"], freshness=_fresh(row["observed_at"], now), recordedAt=recorded,
                 description=row.get("source_label"),
                 **({"observedPrecision": "month"} if row.get("observed_precision") == "month" else {}))
        doc.event("recorded", node_id, recorded, _fact_label(row))
        old = by_id.get(row["supersedes"]) if row["supersedes"] else None
        if old is not None:
            doc.edge(node_id, f"fact:{old['id']}", "replaces")
            doc.event("replaced", node_id, recorded, _fact_label(row), key=f"replaced:{row['id']}")
        if row["source_kind"] in SPEC["documentSources"]:
            _add_report(doc, row, node_id, hospitals, now)


def _report_hospitals(patient: str) -> dict[str, str]:
    """report_import stores `{hospital} App · {title}` as the facts' source text; its card names both."""
    found = {}
    for (raw,) in db.connect().execute("SELECT data_json FROM cards WHERE patient=? AND type='lab.diff'", (patient,)):
        data = json.loads(raw)
        if data.get("source_label") and data.get("panel"):
            found[f"{data['source_label']} App · {data['panel']}"[:200]] = data["source_label"]
    return found


def _add_report(doc: _Map, row: dict, fact_node: str, hospitals: dict[str, str], now: datetime) -> None:
    ref = row["source_ref"] or ""
    title = row["source_text"]
    if ref.startswith("fact:"):  # a correction chain's own reference, not a document
        return
    key = ref or title
    if not key:
        return
    node_id = f"report:{_digest(key)}"
    recorded = _iso(row["recorded_at"])
    observed = _iso(row["observed_at"])
    known = node_id in doc.nodes
    node = doc.node(node_id, "document", "reports", _short(title or SPEC["words"]["reportFallback"]),
                    at=observed, weight=0.9, subtype="report", recordedAt=recorded,
                    freshness=_fresh(row["observed_at"], now))
    if not known:
        doc.event("imported", node_id, recorded, node["label"])
    # A report that spans several dates stands at its first one.
    if observed and (not node["at"] or observed <= node["at"]):
        node["at"] = observed
        if row.get("observed_precision") == "month":
            node["observedPrecision"] = "month"
        else:
            node.pop("observedPrecision", None)
    doc.edge(fact_node, node_id, "rests-on")
    hospital = hospitals.get(title or "")
    if hospital is None and row["source_kind"] == "sim_hospital":
        hospital = row.get("source_label")
    if hospital:
        place = f"hospital:{_digest(hospital)}"
        doc.node(place, "entity", "care", hospital, at=node["at"], weight=0.9, subtype="hospital", freshness=0.8)
        if (earlier := doc.nodes[place]["at"]) and node["at"]:
            doc.nodes[place]["at"] = min(earlier, node["at"])
        doc.edge(node_id, place, "rests-on")


def _doctor(doc: _Map, key: str | None, at: str | None) -> str | None:
    info = capacity.DOCTORS.get(key or "")
    if info is None:
        return None
    node_id = f"doctor:{key}"
    doc.node(node_id, "entity", "care", f"{info['name']} {info['title']}", at=at, weight=0.9, subtype="doctor",
             freshness=0.8, description=info.get("focus"))
    return node_id


def _add_bookings(doc: _Map, patient: str, now: datetime) -> None:
    conn = db.connect()
    for row in conn.execute("SELECT id,service,dept,date,time,status,created_at FROM bookings WHERE patient=?", (patient,)):
        service = bookings.booking_spec(row)
        label = f"{service.get('label') or row['service']} · {row['date']} {row['time']}"
        created = _iso(row["created_at"])
        node_id = f"booking:{row['id']}"
        doc.node(node_id, "page", "visits", label, at=created, weight=0.9 if row["date"] >= now.date().isoformat() else 0.5,
                 subtype="booking", state="current" if row["status"] != "cancelled" else "replaced",
                 freshness=_fresh(row["created_at"], now), recordedAt=created, description=service.get("place"))
        doc.event("booked", node_id, created, label)
        if doctor := _doctor(doc, row["dept"], created):
            doc.edge(node_id, doctor, "links")
    held = conn.execute("SELECT id,items_json,created_at,expires_at FROM proposals WHERE patient=? AND status='held'",
                        (patient,))
    for row in held:
        expires = _when(row["expires_at"])
        if expires is not None and expires <= now:
            continue
        created = _iso(row["created_at"])
        for index, item in enumerate(json.loads(row["items_json"])):
            node_id = f"proposal:{row['id']}:{index}"
            label = f"{item.get('label', '')} · {item.get('date', '')} {item.get('time', '')}".strip(" ·")
            doc.node(node_id, "page", "visits", label, at=created, weight=0.7, subtype="proposal", state="check",
                     freshness=_fresh(row["created_at"], now), recordedAt=created, description=item.get("place"))
            doc.event("proposed", node_id, created, label)
            if doctor := _doctor(doc, item.get("doctor"), created):
                doc.edge(node_id, doctor, "links")


def _add_trials(doc: _Map, patient: str, now: datetime) -> None:
    for job in JobStore().for_patient(patient, latest_only=True):
        if job["status"] != "done":
            continue
        trial = trials_catalogue.get(job["trial_id"]) or {}
        verdict = SPEC["trialVerdicts"].get((job.get("result") or {}).get("verdict"), "")
        label = _short(f"{trial.get('title_zh') or SPEC['words']['trialFallback']}")
        at = _iso(job.get("finished_at") or job.get("started_at"))
        node_id = f"trial:{job['trial_id']}"
        doc.node(node_id, "reference", "trials", label, at=at, weight=0.8, subtype="trial",
                 freshness=_fresh(at, now), recordedAt=at, description=verdict or None)
        doc.event("matched", node_id, at, label)


async def _add_memory(doc: _Map, patient: str, now: datetime, *, sync: bool) -> bool:
    """Memory lines as 「我的记忆」 shows them; returns whether a read of the platform is still running."""
    try:
        data = await memory.patient_snapshot(patient, poll=None if sync else "1")
        lines = memory_items.project(patient, data, hidden=True)
    except Exception:
        log.exception("memory map source memory unavailable")
        doc.missing.append("memory")
        return False
    if data.get("error"):
        doc.missing.append("memory")
    gone = {line["line_id"] for line in lines}
    lines = lines + [{**line, "forgotten": True} for line in data.get("forgotten", []) if line["line_id"] not in gone]
    aliases: dict[str, str] = {}
    for line in lines:
        node_id = line["line_id"]
        aliases[node_id] = node_id
        if line.get("message_id"):
            aliases.setdefault(f"mem:pending-{line['message_id']}", node_id)
        at = _iso(line.get("created_at")) or _iso((line.get("source") or {}).get("date"))
        updated = _iso(line.get("updated_at"))
        replaced = bool(line.get("forgotten"))
        doc.node(node_id, "memory", line.get("category") or "about", _short(line["text"]), at=at,
                 weight=0.5 if replaced else 0.8, state="replaced" if replaced else "current",
                 subtype=line.get("category"), freshness=_fresh(updated or at, now), recordedAt=at)
        if not replaced:
            doc.event("created", node_id, at, _short(line["text"]))
        else:
            doc.event("archived", node_id, _iso(line.get("forgotten_at")) or updated, _short(line["text"]))
    _link_rewrites(doc, patient, aliases)
    return bool(data.get("syncing"))


def _link_rewrites(doc: _Map, patient: str, aliases: dict[str, str]) -> None:
    """`mem_update` stores which line it replaced; draw new -> old while the picture holds both."""
    rows = db.connect().execute(
        "SELECT result_json,created_at FROM write_results WHERE patient=? AND tool='mem_update'", (patient,))
    for raw, created in rows:
        data = json.loads(raw).get("data") or {}
        new, old = aliases.get(data.get("line_id")), aliases.get(data.get("old_line_id"))
        if data.get("status") != "updated" or new is None:
            continue
        if old is None and data.get("old_text"):
            old = data["old_line_id"]
            doc.node(old, "memory", doc.nodes[new]["group"], _short(data["old_text"]), at=doc.nodes[new]["at"],
                     weight=0.3, state="replaced", freshness=0.2)
        if old is not None:
            doc.edge(new, old, "replaces")
            doc.event("replaced", new, _iso(created), doc.nodes[new]["label"])


def _add_recalls(doc: _Map, patient: str) -> None:
    """When a conversation read memory, from the tool log. The log keeps no returned lines, so only a read
    of everything (`mem_open`, `mem_list`) marks cells; a search is one line in the log and marks none."""
    marks = ",".join("?" for _ in RECALL_TOOLS)
    rows = db.connect().execute(
        f"SELECT id,tool,wall_ms FROM tool_calls WHERE patient=? AND ok=1 AND tool IN ({marks}) ORDER BY id DESC LIMIT 100",
        (patient, *RECALL_TOOLS)).fetchall()
    for row in rows:
        at = datetime.fromtimestamp(row["wall_ms"] / 1000, clock.TZ).isoformat(timespec="seconds")
        word = RECALL_TOOLS[row["tool"]]
        doc.event("recalled", "", at, SPEC["words"][word], group="about", key=f"recall:{row['id']}")
        if word != "recallAll":
            continue
        for node in doc.nodes.values():
            if node["type"] == "memory" and node["state"] == "current" and (node["at"] or "") <= at:
                node["recalledAt"] = max(node.get("recalledAt") or "", at)


def _fold(doc: _Map, limit: int) -> int:
    """Keep the newest `limit` cells of each segment; older ones fold into one cell that says how many."""
    groups: dict[str, list[dict]] = {}
    for node in doc.nodes.values():
        groups.setdefault(node["group"], []).append(node)
    folded: dict[str, str] = {}
    for group, members in groups.items():
        if len(members) <= limit:
            continue
        members.sort(key=lambda node: (node["state"] == "current", node["at"] or "", node["id"]), reverse=True)
        older = members[limit - 1:]
        cluster = f"more:{group}"
        for node in older:
            folded[node["id"]] = cluster
            del doc.nodes[node["id"]]
        doc.node(cluster, "cluster", group, f"{SPEC['words']['earlier']} {len(older)}",
                 at=min((node["at"] for node in older if node["at"]), default=None), weight=1.0,
                 count=len(older), memberType=older[0]["type"], freshness=0.4)
    if folded:
        edges, doc.edges = list(doc.edges.values()), {}
        for edge in edges:
            doc.edge(folded.get(edge["from"], edge["from"]), folded.get(edge["to"], edge["to"]), edge["type"])
        for event in doc.events:
            event["ref"] = folded.get(event["ref"], event["ref"])
    return len(folded)


async def build(patient: str, *, sync: bool = False) -> dict:
    now = clock.real.now()
    doc = _Map()
    syncing = await _add_memory(doc, patient, now, sync=sync)
    doc.source("ledger", lambda: _add_ledger(doc, patient, now))
    doc.source("bookings", lambda: _add_bookings(doc, patient, now))
    doc.source("trials", lambda: _add_trials(doc, patient, now))
    doc.source("recalls", lambda: _add_recalls(doc, patient))
    truncated = _fold(doc, SPEC["perSegment"])
    for node in doc.nodes.values():
        node["open"] = None
    edges = [edge for edge in doc.edges.values() if edge["from"] in doc.nodes and edge["to"] in doc.nodes]
    for event in doc.events:
        if node := doc.nodes.get(event["ref"]):
            event.setdefault("group", node["group"])
        elif event["ref"]:
            event["ref"] = ""
    doc.events.sort(key=lambda event: (event["at"], event["id"]), reverse=True)
    return {
        "ok": True, "version": 1, "patient": patient, "now": clock.real.iso(now),
        "you": profile.value(patient, "address_as") or SPEC["self"], "title": SPEC["title"],
        "segments": SPEC["segments"], "verbs": SPEC["verbs"],
        "nodes": list(doc.nodes.values()), "edges": edges, "events": doc.events[:400],
        "truncated": {"nodes": truncated, "edges": 0}, "missing": doc.missing, "syncing": syncing,
    }


# --------------------------------------------------------------------------- routes

async def page(request: Request):
    patient, operator = viewer(request)
    if not patient:
        return _refused(page=True)
    response = FileResponse(PAGE, media_type="text/html", headers=PRIVATE)
    if not operator:
        token = request.query_params.get("t") or request.cookies["sl_page"]
        response.set_cookie("sl_ring_assets", token, max_age=auth.PAGE_TTL_S, path="/static",
                            httponly=True, secure=request.url.scheme == "https", samesite="lax")
    return _keep_credential(request, response, operator)


async def document(request: Request):
    patient, operator = viewer(request)
    if not patient:
        return _refused()
    data = await build(patient, sync=request.query_params.get("sync") == "1")
    return _keep_credential(request, JSONResponse(data, headers=PRIVATE), operator)


def concerns(event: dict, patient: str) -> bool:
    return any((event.get(side) or {}).get("id") == patient for side in ("actor", "target"))


async def changes(patient: str, heartbeat: float = HEARTBEAT_S):
    """SSE frames: one `change` for each bus event about this patient, carrying its kind and id only."""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue(maxsize=200)

    def offer(item):
        if not queue.full():  # a full queue already means "read again"
            queue.put_nowait(item)

    def receive(event):
        if concerns(event, patient):
            loop.call_soon_threadsafe(offer, {"id": event.get("id"), "kind": event.get("kind")})

    unsubscribe = bus.subscribe(receive)
    try:
        yield ": connected\n\n"
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), heartbeat)
            except TimeoutError:
                yield ": heartbeat\n\n"
                continue
            yield f"event: change\ndata: {json.dumps(item, ensure_ascii=False)}\n\n"
    finally:
        unsubscribe()


async def stream(request: Request):
    patient, operator = viewer(request)
    if not patient:
        return _refused()
    response = StreamingResponse(changes(patient), media_type="text/event-stream",
                                 headers={**PRIVATE, "X-Accel-Buffering": "no"})
    return _keep_credential(request, response, operator)


def routes():
    return [
        Route("/m/ring", page, name="patient_memory_ring"),
        Route("/m/api/memory-map", document, name="patient_memory_map"),
        Route("/m/api/memory-map/stream", stream, name="patient_memory_map_stream"),
    ]
