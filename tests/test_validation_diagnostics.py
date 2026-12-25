import json
from infra.validation_diagnostics import validation_error_message, wire_stop_reason


def test_stop_reason_is_reported():
    message = validation_error_message(ValueError("bad JSON"), {
        "response_stop_reason": "max_tokens", "response_model_turn": 3,
    })
    assert "max_tokens" in message and "model turn: 3" in message
    assert "unknown" in validation_error_message(ValueError("bad"))


def test_wire_reason_matches_output(tmp_path):
    path = tmp_path / "wire.jsonl"
    path.write_text(json.dumps({"output_text": "partial", "stop_reason": "max_tokens"}) + "\n")
    assert wire_stop_reason(path, "partial") == "max_tokens"
    assert wire_stop_reason(path, "different") is None
