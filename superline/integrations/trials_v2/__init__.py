"""Round 3 trials catalogue."""
from .records import normalize, title
from .store import SEED, Store
from .view import make_card, sort_key, summary


def catalogue():
    store = Store()
    if SEED.is_file():
        store.import_seed(once=True)
    return store
