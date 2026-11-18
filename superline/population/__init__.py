"""Population and event engine (S2 owns). Interface: docs/contracts/06-population.md. P0 stub:
no-ops so S1 can run before S2 is merged."""
STUB = True


def state_of(patient):
    return {}


def apply_external(event):
    return None


def mark_live(patient):
    return None


def prescreen(criteria):
    raise NotImplementedError("S2")


def snapshot():
    raise NotImplementedError("S2")


def routes():
    return []
