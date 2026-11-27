import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from superline import recognition
from superline.app import create_app


def test_private_recognition_transport(monkeypatch):
    for bad in ["http://example.org", "https://u:p@example.org", "https://example.org?key=1"]:
        monkeypatch.setenv("SUPERLINE_DOCS_BASE", bad)
        with pytest.raises(ValueError):
            recognition.service_base("SUPERLINE_DOCS_BASE")
    for safe in ["http://127.0.0.1:18454", "https://voice.test"]:
        monkeypatch.setenv("SUPERLINE_DOCS_BASE", safe)
        assert recognition.service_base("SUPERLINE_DOCS_BASE") == safe


def test_unknown_device_cannot_open_recognition_socket(tmp_db):
    client = TestClient(create_app())
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(recognition.PREFIX + "/realtime", headers={"Authorization": "Bearer invalid"}):
            pytest.fail("unknown credential was accepted")
    assert not recognition.active
