"""GLM-backed Claude Code agent used for bounded Stage J package repair."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Callable

from .glm_accounting_proxy import GLMAccountingProxy, GLMUsageMeter
from .provider_config import GLM_CLAUDE_CODE_MODEL, glm_claude_code_env, glm_upstream_config


def _json_from_text(text: str) -> Any:
    text = text.strip()
    if text.startswith("```"):
        import re
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise
        return json.loads(text[start:end + 1])


class StageJRepairAgent:
    """Run Claude Code on GLM with a repair-specific budget and wall-clock cap."""

    def __init__(self, output_dir: Path, sandbox: Any, *, max_cost_usd: float = 0.75,
                 timeout_seconds: int = 30 * 60,
                 progress: Callable[[dict[str, Any]], None] | None = None):
        self.output_dir = output_dir
        self.sandbox = sandbox
        self.max_cost_usd = max_cost_usd
        self.timeout_seconds = timeout_seconds
        self.progress = progress

    def run(self, prompt: str) -> dict[str, Any]:
        return asyncio.run(self._run(prompt))

    async def _run(self, prompt: str) -> dict[str, Any]:
        try:
            from claude_agent_sdk import (
                AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, ResultMessage,
                TextBlock, ToolUseBlock, create_sdk_mcp_server, tool,
            )
        except ImportError as exc:
            raise RuntimeError("install Claude Code support with: python -m pip install -e '.[stage-j]'") from exc

        started = time.monotonic()
        calls = 0
        transcript: list[dict[str, Any]] = []
        assistant_turn_usages: list[dict[str, Any]] = []
        final_text = ""
        result_text = ""
        result_data: dict[str, Any] = {}
        sandbox_info: dict[str, Any] | None = None
        sandbox_stop: dict[str, Any] | None = None
        error: str | None = None
        deadline: float | None = None
        self.output_dir.mkdir(parents=True, exist_ok=True)
        upstream, api_key = glm_upstream_config()
        meter = GLMUsageMeter(max_cost_usd=self.max_cost_usd, phase="stage_j_repair")

        @tool("code_exec", "Run a bounded shell command in the isolated Stage J repair workspace.", {"cmd": str})
        async def code_exec(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            command = str(args.get("cmd", ""))
            remaining = (deadline - time.monotonic()) if deadline is not None else 0
            if remaining <= 0:
                result = {"returncode": None, "stdout": "", "stderr": "repair time limit reached", "timed_out": True}
            else:
                result = self.sandbox.execute(command, max(1, min(600, int(remaining))))
            transcript.append({"type": "tool_result", "name": "code_exec", "input": args, "result": result})
            if self.progress:
                self.progress({"stage": "J/repair", "state": "working",
                               "message": f"Repair shell command {calls} returned code {result.get('returncode')}"})
            return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}

        @tool("budget_status", "Show estimated GLM spend and remaining budget for this repair attempt.", {})
        async def budget_status(_: dict[str, Any]) -> dict[str, Any]:
            status = meter.status()
            transcript.append({"type": "tool_result", "name": "budget_status", "result": status})
            return {"content": [{"type": "text", "text": json.dumps(status, ensure_ascii=False)}]}

        server = create_sdk_mcp_server(name="taskforge_stage_j_repair", version="1.0.0",
                                       tools=[code_exec, budget_status])
        options: Any = None
        client: Any = None
        try:
            sandbox_info = self.sandbox.start()
            deadline = time.monotonic() + self.timeout_seconds
            with GLMAccountingProxy(upstream, api_key, meter) as proxy:
                options = ClaudeAgentOptions(
                    model=GLM_CLAUDE_CODE_MODEL,
                    cwd=str(self.sandbox.workspace),
                    system_prompt=(
                        "You are TaskForge Stage J's package repair agent. Inspect the complete package, "
                        "the read-only before snapshot, and solver evidence. Use code_exec for all file "
                        "inspection and edits. Check budget_status when useful. Return the required JSON "
                        "repair summary when finished. Do not use network or other tools."
                    ),
                    tools=[], mcp_servers={"taskforge_stage_j_repair": server},
                    allowed_tools=["mcp__taskforge_stage_j_repair__code_exec",
                                   "mcp__taskforge_stage_j_repair__budget_status"],
                    permission_mode="dontAsk", setting_sources=[], strict_mcp_config=True,
                    max_turns=None, max_budget_usd=None,
                    env=glm_claude_code_env(proxy_url=proxy.base_url, max_output_tokens=64_000),
                )

                async def drive_agent() -> None:
                    nonlocal final_text, result_text, result_data, error
                    async with ClaudeSDKClient(options=options) as client:
                        await client.query(prompt)
                        async for message in client.receive_response():
                            if isinstance(message, AssistantMessage):
                                usage = getattr(message, "usage", None)
                                if isinstance(usage, dict):
                                    assistant_turn_usages.append(usage)
                                blocks = []
                                for block in message.content:
                                    if isinstance(block, ToolUseBlock):
                                        blocks.append({"type": "tool_use", "name": block.name, "input": block.input})
                                    elif isinstance(block, TextBlock):
                                        blocks.append({"type": "text", "text": block.text})
                                        final_text += block.text
                                transcript.append({"type": "assistant", "content": blocks, "usage": usage})
                            elif isinstance(message, ResultMessage):
                                result_text = getattr(message, "result", None) or final_text
                                result_data = {
                                    "session_id": getattr(message, "session_id", None),
                                    "num_turns": getattr(message, "num_turns", None),
                                    "usage": getattr(message, "usage", None),
                                    "model_usage": getattr(message, "model_usage", None),
                                    "is_error": getattr(message, "is_error", False),
                                    "errors": getattr(message, "errors", None),
                                }
                                transcript.append({"type": "result", **result_data})
                                if result_data["is_error"]:
                                    error = str(result_data["errors"] or "Claude Code repair agent failed")

                await asyncio.wait_for(drive_agent(), timeout=max(0.1, deadline - time.monotonic()))
        except TimeoutError:
            error = f"Stage J repair exceeded its {self.timeout_seconds}-second wall-clock limit"
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        finally:
            if sandbox_info is not None:
                sandbox_stop = self.sandbox.stop()
            self._write_transcript(transcript, meter, sandbox_stop)

        status = meter.status()
        try:
            repair_result = _json_from_text(result_text) if result_text.strip() and error is None else {}
        except Exception as exc:
            repair_result = {}
            error = f"{type(exc).__name__}: invalid repair response: {exc}"
        result = {
            **repair_result,
            "agent_status": "completed" if error is None else "failed",
            "error": error,
            "model": GLM_CLAUDE_CODE_MODEL,
            "harness": "claude-agent-sdk",
            "elapsed_seconds": time.monotonic() - started,
            "time_limit_seconds": self.timeout_seconds,
            "max_cost_usd": self.max_cost_usd,
            "estimated_glm_cost_usd": status.get("estimated_spent_usd"),
            "glm_accounting": status,
            "tool_calls": calls,
            "assistant_turn_usage_count": len(assistant_turn_usages),
            "agent_result": result_data,
            "sandbox": sandbox_info,
            "sandbox_stop": sandbox_stop,
            "transcript": str((self.output_dir / "repair-agent-transcript.json").resolve()),
        }
        (self.output_dir / "result.json").write_text(
            json.dumps(result, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8"
        )
        return result

    def _write_transcript(self, transcript: list[dict[str, Any]], meter: GLMUsageMeter,
                          sandbox_stop: dict[str, Any] | None) -> None:
        payload = {"events": transcript, "glm_accounting": meter.status(), "sandbox_stop": sandbox_stop}
        (self.output_dir / "repair-agent-transcript.json").write_text(
            json.dumps(payload, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8"
        )
