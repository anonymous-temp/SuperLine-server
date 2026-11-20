import os
import tempfile

import pytest

# Every test run uses a throwaway home and fake integrations unless a test says otherwise.
_tmp = tempfile.mkdtemp(prefix="superline-test-")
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
