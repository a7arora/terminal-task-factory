import asyncio
from pathlib import Path
from unittest.mock import patch

from infra.json_repair_agent import repair_json_output


def test_validation_resumes_session_with_remaining_and_supplement(tmp_path):
    captured = {}

    class FakeAgent:
        def __init__(self, output_dir, phase, **kwargs):
            captured.update(kwargs)
            self.timeout_seconds = kwargs["timeout_seconds"]
            self.tool_calls = []
            self.meter = self

        def status(self):
            return {"estimated_spent_usd": 0.01}

        def remaining_time(self):
            return self.timeout_seconds

        async def run(self, prompt, system, tools, handler, **kwargs):
            captured["prompt"] = prompt
            return {"text": '{"ok": true}'}

    with patch("infra.json_repair_agent.BoundedAuthoringAgent", FakeAgent):
        _, value, metadata = asyncio.run(repair_json_output(
            stage="Stage B", original_prompt="request", invalid_output="bad",
            validation_error="missing ok", validator=lambda text: __import__("json").loads(text),
            output_dir=tmp_path / "correction",
            origin_result={"session_id": "session-1", "session_working_directory": str(tmp_path),
                           "glm_accounting": {"estimated_remaining_usd": 0.30},
                           "time_limit_seconds": 1800, "elapsed_seconds": 1200},
        ))
    assert value == {"ok": True}
    assert captured["resume_session_id"] == "session-1"
    assert captured["working_directory"] == Path(tmp_path)
    assert abs(captured["max_cost_usd"] - 0.45) < 1e-8
    assert captured["timeout_seconds"] == 1500
    assert "missing ok" in captured["prompt"]
    assert metadata["resumed_session_id"] == "session-1"
