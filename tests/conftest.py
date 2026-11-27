import asyncio
import os
import shutil
import tempfile

import pytest

# Every test run uses a throwaway home and fake integrations unless a test says otherwise.
_scratch = tempfile.TemporaryDirectory(prefix="superline-test-")
_tmp = _scratch.name
os.environ.setdefault("SUPERLINE_HOME", _tmp)
os.environ.setdefault("SUPERLINE_SECRETS_DIR", os.path.join(_tmp, "secrets"))
os.environ.setdefault("SUPERLINE_MEMORY", "fake")
os.environ.setdefault("SUPERLINE_FRONTIER", "fake")
os.environ.setdefault("SUPERLINE_MATCHING", "fake")
os.environ.setdefault("SUPERLINE_POP_N", "20000")
os.environ.setdefault("SUPERLINE_DOC_N", "15000")
os.environ.setdefault("SUPERLINE_DETAIL_N", "1000")


@pytest.fixture(autouse=True)
def wall_clock(monkeypatch):
    """Keep the dated clinical fixtures stable without coupling wall time to simulation."""
    from datetime import datetime

    from superline import clock

    class WallClock:
        def __init__(self):
            self.set("2026-11-18T08:00:00+08:00")

        def set(self, stamp):
            self.now = datetime.fromisoformat(stamp)

    wall = WallClock()
    monkeypatch.setattr(clock.real, "now", lambda: wall.now)
    return wall


@pytest.fixture
def tmp_db(tmp_path):
    from superline import db
    path = tmp_path / "t.db"
    conn = db.connect(path)
    yield conn


@pytest.fixture
def tmp_path(tmp_path):
    """Release each test's population and SQLite journals before the next case."""
    from superline import db, population

    yield tmp_path
    # A fixture without the app lifespan can lazily create the population through a ledger write.
    if isinstance(population._state, population.Population) and population._task is None:
        asyncio.run(population._shutdown())
    db.close_all()
    # Keep the directory name reserved so SQLite never sees a recycled path.
    if tmp_path.is_dir():
        for child in tmp_path.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
