"""Ledger (S1 owns). Interface: docs/contracts/03-ledger.md. P0 stub."""
STUB = True


def add_fact(patient, point, value, observed_at, source_kind, source_ref=None, request_id=None, source_text=None):
    raise NotImplementedError("S1")


def facts(patient, point=None, since=None, until=None, status="active"):
    raise NotImplementedError("S1")


def latest(patient, point):
    raise NotImplementedError("S1")


def timeline(patient, since=None, until=None):
    raise NotImplementedError("S1")


def routes():
    return []
