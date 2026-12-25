"""Attach model completion metadata to validation diagnostics."""
from typing import Any
import json
from pathlib import Path


def wire_stop_reason(path: Path, text: str) -> str | None:
    """Find the wire completion corresponding to the final text block."""
    if not text or not path.exists():
        return None
    try:
        with path.open(encoding="utf-8") as stream:
            records = stream.readlines()
        for line in reversed(records):
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            output = record.get("output_text")
            if isinstance(output, str) and output.strip() == text.strip():
                return record.get("stop_reason")
    except OSError:
        pass
    return None


def validation_error_message(error: Exception, response: dict[str, Any] | None = None) -> str:
    response = response or {}
    reason = response.get("response_stop_reason")
    turn = response.get("response_model_turn")
    terminal = (response.get("agent_result") or {}).get("terminal_reason")
    return (f"{type(error).__name__}: {error}\n"
            f"Response stop reason: {reason or 'unknown'}; "
            f"model turn: {turn if turn is not None else 'unknown'}; "
            f"agent terminal reason: {terminal or 'unknown'}")
