"""Page-token protected data used by the mobile pages."""
import json

from starlette.responses import StreamingResponse

from .. import clock, db, ledger, wm
from ..hospital import bookings
from ..integrations.base import Unavailable
from . import problem
from .audit import AuditRoute as Route
from .auth import PRIVATE, page_required, respond
from .store import get_card


@page_required
async def trajectory(request):
    patient = request.state.patient
    query = request.query_params
    try:
        data = ledger.timeline(patient, query.get("since"), query.get("until"), limit=100)
    except ledger.RuleError as exc:
        return problem(exc)
    return respond({"patient": patient, "timeline": data, "bookings": bookings.list_bookings(patient),
                    "proposals": bookings.list_proposals(patient)})


@page_required
async def facts(request):
    query = request.query_params
    try:
        data = ledger.facts(request.state.patient, query.get("point"), query.get("since"), query.get("until"), limit=100)
    except ledger.RuleError as exc:
        return problem(exc)
    return respond({"facts": data})


@page_required
async def memory(request):
    from ..tools.memory import memory_view
    try:
        data = await memory_view(request.state.patient)
    except (ModuleNotFoundError, NotImplementedError, Unavailable):
        return respond({"error": "现在取不到记忆服务"}, 503)
    return respond(data)


@page_required
async def foryou(request):
    patient = request.state.patient
    rows = db.connect().execute(
        "SELECT id FROM cards WHERE patient=? AND type IN ('push.news','push.trial') ORDER BY created_at DESC LIMIT 50",
        (patient,),
    )
    return respond({"cards": [get_card(patient, row[0]) for row in rows]})


@page_required
async def forecast(request):
    query = request.query_params
    try:
        weeks = int(query.get("weeks", "16"))
        sets = int(query["pfmt_sets_per_day"]) if "pfmt_sets_per_day" in query else None
        if not 4 <= weeks <= 52 or (sets is not None and not 0 <= sets <= 6):
            raise ValueError
    except ValueError:
        return respond({"error": "推演参数有误"}, 400)
    scenario = None if sets is None else {"pfmt_sets_per_day": sets}
    args = {"patient": request.state.patient, "weeks": weeks, "n": 1000, "scenario": scenario, "stream": True}
    try:
        batches = wm.predict_stream(args)
        first = await anext(batches, None)
    except NotImplementedError:
        return respond({"error": "现在取不到恢复推演"}, 503)

    def line(item):
        return (item.rstrip("\n") if isinstance(item, str) else json.dumps(item, ensure_ascii=False)) + "\n"

    async def stream():
        try:
            if first is not None:
                yield line(first)
            async for item in batches:
                yield line(item)
        finally:
            await batches.aclose()

    return StreamingResponse(stream(), media_type="application/x-ndjson", headers={
        **PRIVATE, "X-Superline-Time": clock.iso(), "X-Superline-Today": clock.today().isoformat(),
    })


def routes():
    return [
        Route("/m/api/trajectory", trajectory), Route("/m/api/ledger", facts),
        Route("/m/api/forecast", forecast), Route("/m/api/memory", memory), Route("/m/api/foryou", foryou),
    ]
