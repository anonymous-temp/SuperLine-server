"""Initialize the ledger snapshot in the configured local database."""
from superline import clock, db
from superline.config import CONFIG
from superline.ledger.seed import seed


if __name__ == "__main__":
    clock.restore(db.connect(), CONFIG.start)
    seed()
