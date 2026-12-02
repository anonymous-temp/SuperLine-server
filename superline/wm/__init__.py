"""Public world-model API (docs/contracts/05-forecast.md), for every disease in data/diseases/."""

import json

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from superline import clock, ledger, profile
from superline.appapi.auth import operator_required

from . import _spec as specs
from ._course import population_step
from ._decay import Transition
from ._inputs import RequestError, number, read_facts, snapshot
from ._model import delay_seconds, metadata, stream
from ._service import (
    attribution, baseline, cohort, disease_for, impact, input_gaps, inputs_for, model_time, peers, predict, predict_stream,
    prepare_stream, state,
)

__all__ = [
    "state", "predict", "predict_stream", "baseline", "peers", "impact", "attribution",
    "specs", "transition", "population_step", "disease_of", "routes",
]

_transitions = {}


def transition(spec):
    """The population transition of a `log_decay` spec, built once from its matrix."""
    if spec.id not in _transitions:
        _transitions[spec.id] = Transition(spec)
    return _transitions[spec.id]


def disease_of(patient, now=None):
    """The spec that describes this patient from his ledger (or cohort profile), else None."""
    spec, _ = inputs_for(patient, now or model_time(patient))
    return spec


def series(patient, point, now):
    """[(observed datetime, value)] of one point's positive numbers as the engine reads them (corrections applied)."""
    return [(fact.observed, value) for fact in snapshot(read_facts(patient, point=point), now)
            if (value := number(fact.value)) is not None and value > 0]


def care_plan(patient):
    if not patient:
        return {}
    spec = disease_of(patient, clock.real.now())
    return spec.raw.get("care", {}) if spec else {}


def recorded_disease_id(patient):
    """Identify a patient's selected or recorded disease independently of the synthetic population."""
    if condition := profile.value(patient, "condition"):
        return condition["spec_id"] if condition["spec_id"] != "other" else None
    if spec_id := profile.value(patient, "forecast_spec"):
        return spec_id
    keys = {row["point"] for row in ledger.facts(patient, until=clock.real.iso()) if row["source_kind"] != "sim"}
    spec = specs.identify(keys)
    return spec.id if spec else None


def init():
    """Nothing to warm: every answer is computed from the asking patient's own ledger on demand."""


def error_response(message: str, status: int):
    return JSONResponse({"error": message, **metadata(clock.now())}, status_code=status)


async def ndjson(forecast, now, delay):
    async for line in stream(forecast, now, delay):
        yield json.dumps(line, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"


def endpoint(handler):
    async def handle(request):
        try:
            body = await request.json()
        except ValueError:
            return error_response("请求正文必须为 JSON。", 400)
        if not isinstance(body, dict):
            return error_response("请求正文必须为 JSON 对象。", 400)
        try:
            if handler is predict and body.get("stream") is True:
                from ._inputs import patient_id
                now = model_time(patient_id(body))
                forecast = await run_in_threadpool(prepare_stream, body, now)
                response = StreamingResponse(ndjson(forecast, now, delay_seconds()), media_type="application/x-ndjson")
            else:
                response = JSONResponse(await run_in_threadpool(handler, body))
        except RequestError as exc:
            return error_response(str(exc), 400)
        return response

    return operator_required(handle)


def routes():
    return [
        Route(f"/wm/v1/{handler.__name__}", endpoint(handler), methods=["POST"], name=f"wm_{handler.__name__}")
        for handler in (state, predict, baseline, peers, impact, attribution)
    ]
