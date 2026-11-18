import json

from superline import auth
from superline.config import CONFIG


def test_device_operator_page(tmp_path, monkeypatch):
    monkeypatch.setattr(CONFIG, "secrets_dir", tmp_path)
    (tmp_path / "devices.json").write_text(json.dumps({"tok-zhou-123456": "P000043"}))
    (tmp_path / "operator.token").write_text("op-secret")
    assert auth.device_patient("Bearer tok-zhou-123456") == "P000043"
    assert auth.device_patient("Bearer nope") is None and auth.device_patient(None) is None
    t = auth.mint_page_token("P000043")
    assert auth.check_page_token(t) == "P000043"
    assert auth.check_page_token(t[:-2] + "xx") is None
    assert auth.check_page_token(auth.mint_page_token("P000043", ttl_s=-1)) is None

    class R:
        query_params = {"k": "op-secret"}
        cookies = {}
    assert auth.operator_ok(R())
    R.query_params = {"k": "bad"}
    assert not auth.operator_ok(R())
