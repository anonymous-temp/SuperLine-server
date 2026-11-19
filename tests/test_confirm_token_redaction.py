"""The audit log must redact every confirmation token shape, including one ending in '-' or glued to a word."""
from superline.tools import redact_reason


def test_audit_reason_redacts_tokens_ending_in_dash_and_glued():
    tokens = ["cfm_" + "A" * 31 + "-", "cfm_" + "-" * 32, "cfm_" + "b" * 31 + "_"]
    for token in tokens:
        out = redact_reason(f"submit with x{token} and {token}. device dev-token-xyz", "dev-token-xyz")
        assert "cfm_" not in out and "dev-token-xyz" not in out, out
    assert redact_reason(None, "dev") is None
