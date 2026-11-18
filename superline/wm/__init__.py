"""Forecast / world-model interface (S3 owns). Interface: docs/contracts/05-forecast.md. P0 stub."""
STUB = True


def state(req):
    raise NotImplementedError("S3")


def predict(req):
    raise NotImplementedError("S3")


async def predict_stream(req):
    raise NotImplementedError("S3")
    yield  # pragma: no cover


def baseline(req):
    raise NotImplementedError("S3")


def peers(req):
    raise NotImplementedError("S3")


def impact(req):
    raise NotImplementedError("S3")


def attribution(req):
    raise NotImplementedError("S3")


def routes():
    return []
