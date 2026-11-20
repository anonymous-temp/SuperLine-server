"""The platform's confirm path is URL-encoded; it must still be accepted (lab 2026-11-20: every turn failed)."""
import pytest

from superline.integrations.base import Unavailable
from superline.integrations.memory import _confirm_path


def test_encoded_confirm_path_is_accepted():
    raw = "/api/agent-memory/v1/notes/runtime-note%3A042603cf7199b83c/confirm"
    assert _confirm_path(raw, "/api/agent-memory/v1") == "/notes/runtime-note:042603cf7199b83c/confirm"


def test_traversal_is_still_refused():
    with pytest.raises(Unavailable):
        _confirm_path("/api/agent-memory/v1/notes/..%2F..%2Fadmin/confirm", "/api/agent-memory/v1")
