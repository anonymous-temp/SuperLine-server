"""Serve a patient snapshot using the phone's wall clock."""
from starlette.responses import JSONResponse

from ..tools import overview
from .auth import PRIVATE, device_required


@device_required
async def get(request):
    data = overview.patient_snapshot(request.state.patient)
    return JSONResponse({**data, "server_time": data["as_of"], "today": data["as_of"][:10]}, headers=PRIVATE)
