"""GLM-backed Claude Code agent for Stage I task validity and difficulty review."""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any, Callable

from infra.glm_accounting_proxy import GLMAccountingProxy, GLMUsageMeter
from infra.agent_timer import AgentTimer
from infra.model_output_logging import record_anthropic_output
from infra.async_bridge import run_async_sync
from infra.json_repair_agent import RepairAgentStop, repair_json_output
from infra.json_response import parse_json_object_response
from infra.backends.claude.provider_config import GLM_CLAUDE_CODE_MODEL, glm_claude_code_env, glm_upstream_config
from infra.pipeline_limits import model_token_limit, warning_threshold_fraction
from infra.pipeline_limits import agent_limits
from infra.backends import AgentSpec
from infra.backends.claude import ClaudeConversation, create_mcp_server, sdk_tool
from infra.tool_call_logging import append_tool_call_markdown, log_tool_call


def _json_from_text(text: str) -> Any:
    return parse_json_object_response(text, source='Stage I judge response')


class RefinementJudgeAgent:
    """Run the Stage I judge in an isolated, writable copy of the task evidence."""

    def __init__(self, output_dir: Path, sandbox: Any, *, max_cost_usd: float | None = None,
                 timeout_seconds: int | None = None,
                 progress: Callable[[dict[str, Any]], None] | None = None):
        limits = agent_limits("I", "judge")
        self.output_dir = output_dir
        self.sandbox = sandbox
        self.max_cost_usd = float(limits["cost_limit_usd"] if max_cost_usd is None else max_cost_usd)
        self.timeout_seconds = int(limits["time_limit_seconds"] if timeout_seconds is None else timeout_seconds)
        self.progress = progress

    def run(self, prompt: str) -> dict[str, Any]:
        timer = AgentTimer()
        return run_async_sync(lambda: self._run(prompt, timer), self.timeout_seconds + 30,
                              agent_timer=timer)

    async def _run(self, prompt: str, timer: AgentTimer) -> dict[str, Any]:
        started = timer.started_at
        calls = 0
        transcript: list[dict[str, Any]] = []
        assistant_turn_usages: list[dict[str, Any]] = []
        final_text = ""
        result_text = ""
        result_data: dict[str, Any] = {}
        sandbox_info: dict[str, Any] | None = None
        sandbox_stop: dict[str, Any] | None = None
        error: str | None = None
        self.output_dir.mkdir(parents=True, exist_ok=True)
        upstream, api_key = glm_upstream_config()
        meter = GLMUsageMeter(max_cost_usd=self.max_cost_usd, phase="stage_i_judge")

        @sdk_tool("code_exec", "Run a bounded shell command in the isolated Stage I judge workspace.", {"cmd": str})
        async def code_exec(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            remaining = timer.remaining_seconds(self.timeout_seconds) or 0.0
            if remaining <= 0:
                result = {"returncode": None, "stdout": "", "stderr": "judge time limit reached", "timed_out": True}
            else:
                command = str(args.get("cmd", ""))
                if self.progress:
                    log_tool_call(self.progress, "I/judge", "taskforge_stage_i_judge", "code_exec")
                result = self.sandbox.execute(command, max(1, min(600, int(remaining))))
            transcript.append({"type": "tool_result", "name": "code_exec", "input": args, "result": result})
            append_tool_call_markdown(self.output_dir / "tool_calls.md", server="taskforge_stage_i_judge",
                                      tool="code_exec", inputs=args, outputs=result, call_number=calls)
            return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}

        @sdk_tool("budget_status", "Show estimated GLM spend and remaining budget for this judge attempt.", {})
        async def budget_status(_: dict[str, Any]) -> dict[str, Any]:
            status = meter.status()
            transcript.append({"type": "tool_result", "name": "budget_status", "result": status})
            if self.progress:
                log_tool_call(self.progress, "I/judge", "taskforge_stage_i_judge", "budget_status")
            append_tool_call_markdown(self.output_dir / "tool_calls.md", server="taskforge_stage_i_judge",
                                      tool="budget_status", inputs={}, outputs=status, call_number=calls + 1)
            return {"content": [{"type": "text", "text": json.dumps(status, ensure_ascii=False)}]}

        server = create_mcp_server(name="taskforge_stage_i_judge", version="1.0.0",
                                       tools=[code_exec, budget_status])
        result_data = {}
        try:
            with GLMAccountingProxy(
                upstream, api_key, meter, request_deadline_seconds=self.timeout_seconds,
                agent_timer=timer,
                warning_after_cost_usd=self.max_cost_usd * warning_threshold_fraction(),
                warning_after_seconds=self.timeout_seconds * warning_threshold_fraction(),
                warning_time_limit_seconds=self.timeout_seconds,
                started_at=started,
            ) as proxy:
                time_budget_minutes = self.timeout_seconds // 60
                spec = AgentSpec(
                    role_instructions=(
                        "You are TaskForge Stage I's benchmark judge. Inspect the task package and all solver "
                        "trial evidence using code_exec. You may create experiments in this disposable judge "
                        "workspace. Do not use network or tools other than the supplied workspace tools. "
                        f"There is no fixed tool-call limit; work within this judge run's cost and {time_budget_minutes}-minute time limits. "
                        "Return only the required JSON judgment when finished."
                    ),
                    model=GLM_CLAUDE_CODE_MODEL,
                    working_directory=self.sandbox.workspace,
                    mcp_servers={"taskforge_stage_i_judge": server},
                    allowed_tools=("mcp__taskforge_stage_i_judge__code_exec",
                                   "mcp__taskforge_stage_i_judge__budget_status"),
                    permission_mode="dontAsk", setting_sources=(), strict_mcp_config=True,
                    max_turns=None, max_budget_usd=None,
                    environment=glm_claude_code_env(proxy_url=proxy.base_url, max_output_tokens=model_token_limit("I", "judge")),
                    confinement={"sandbox": self.sandbox},
                )

                async def drive_agent() -> None:
                    nonlocal final_text, result_text, result_data, error
                    async with ClaudeConversation(spec) as client:
                        await client.send(prompt)
                        async for message in client.receive():
                            if message.kind == "assistant":
                                usage = message.data.get("usage")
                                if isinstance(usage, dict):
                                    assistant_turn_usages.append(usage)
                                model_output = record_anthropic_output(
                                    model=GLM_CLAUDE_CODE_MODEL, stage="I/judge",
                                    call_index=len(assistant_turn_usages),
                                    response={"content": list(message.blocks), "usage": usage or {}},
                                    path=self.output_dir / "model-outputs.jsonl",
                                    source="claude_agent_sdk_assistant_message",
                                )
                                transcript.append(model_output)
                                blocks = []
                                for block in message.blocks:
                                    if block["type"] == "tool_use":
                                        blocks.append({"type": "tool_use", "name": block["name"], "input": block["input"]})
                                    elif block["type"] == "text":
                                        blocks.append({"type": "text", "text": block["text"]})
                                        final_text += block["text"]
                                transcript.append({"type": "assistant", "content": blocks, "usage": usage})
                            elif message.kind == "result":
                                result_text = message.data.get("result") or final_text
                                result_data = {
                                    "session_id": message.data.get("session_id"),
                                    "num_turns": message.data.get("num_turns"),
                                    "usage": message.data.get("usage"),
                                    "model_usage": message.data.get("model_usage"),
                                    "is_error": message.data.get("is_error", False),
                                    "errors": message.data.get("errors"),
                                }
                                transcript.append({"type": "result", **result_data})
                                if result_data["is_error"]:
                                    error = str(result_data["errors"] or "Stage I judge agent failed")

                while True:
                    try:
                        await timer.wait_for(drive_agent(), self.timeout_seconds)
                    except Exception:
                        if not proxy.consume_agent_restart_request():
                            raise
                        final_text = result_text = ""
                        result_data = error = None
                        continue
                    if not proxy.consume_agent_restart_request():
                        break
                    final_text = result_text = ""
                    result_data = error = None
        except TimeoutError:
            error = f"Stage I judge exceeded its {self.timeout_seconds}-second wall-clock limit"
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        finally:
            sandbox_info = self.sandbox.session_info
            sandbox_stop = self.sandbox.session_stop
            self._write_transcript(transcript, meter, sandbox_stop)

        accounting = meter.status()
        json_repair = None
        if error is None:
            try:
                judgment = _json_from_text(result_text)
                if not isinstance(judgment, dict):
                    raise ValueError("judge response must be a JSON object")
            except Exception as exc:
                result_text, judgment, json_repair = await repair_json_output(
                    stage="Stage I judge", original_prompt=prompt, invalid_output=result_text,
                    validation_error=f"{type(exc).__name__}: {exc}",
                    validator=lambda text: _require_object(text),
                    output_dir=self.output_dir / "json-repair-agent", progress=self.progress,
                )
        else:
            judgment = {}
        result = {
            **judgment,
            "agent_status": "completed" if error is None else "failed",
            "error": error,
            "model": GLM_CLAUDE_CODE_MODEL,
            "harness": "claude-agent-sdk",
            "elapsed_seconds": timer.elapsed_seconds(),
            "wall_elapsed_seconds": time.monotonic() - started,
            "time_limit_seconds": self.timeout_seconds,
            "max_cost_usd": self.max_cost_usd,
            "estimated_glm_cost_usd": accounting.get("estimated_spent_usd"),
            "glm_accounting": accounting,
            "glm_rate_limit_events": list(proxy.rate_limit_events) if "proxy" in locals() else [],
            "glm_rate_limit_failure": any(event.get("exhausted") for event in proxy.rate_limit_events) if "proxy" in locals() else False,
            "glm_upstream_retry_events": list(proxy.upstream_retry_events) if "proxy" in locals() else [],
            "glm_agent_recovery_events": list(proxy.agent_recovery_events) if "proxy" in locals() else [],
            "usage_recovery_events": list(proxy.usage_recovery_events) if "proxy" in locals() else [],
            "warning_events": list(proxy.warning_events) if "proxy" in locals() else [],
            "json_repair_agent": json_repair,
            "tool_calls": calls,
            "assistant_turn_usage_count": len(assistant_turn_usages),
            "agent_result": result_data,
            "sandbox": sandbox_info,
            "sandbox_stop": sandbox_stop,
            "transcript": str((self.output_dir / "judge-agent-transcript.json").resolve()),
            "model_outputs_transcript": str((self.output_dir / "model-outputs.jsonl").resolve()),
        }
        (self.output_dir / "result.json").write_text(
            json.dumps(result, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8"
        )
        return result

    def _write_transcript(self, transcript: list[dict[str, Any]], meter: GLMUsageMeter,
                          sandbox_stop: dict[str, Any] | None) -> None:
        payload = {"events": transcript, "glm_accounting": meter.status(), "sandbox_stop": sandbox_stop}
        (self.output_dir / "judge-agent-transcript.json").write_text(
            json.dumps(payload, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8"
        )


def _require_object(text: str) -> dict[str, Any]:
    value = _json_from_text(text)
    if not isinstance(value, dict):
        raise ValueError("response must be a JSON object")
    required = {
        "verifiable", "grading_issues", "task_issues", "summary",
        "verifiability_findings", "difficulty_findings", "revision_brief",
    }
    if set(value) != required:
        raise ValueError(f"response must contain exactly these fields: {sorted(required)}")
    if any(not isinstance(value.get(key), bool) for key in ("verifiable", "grading_issues", "task_issues")):
        raise ValueError("verifiability fields must be booleans")
    if value["verifiable"] != (not value["grading_issues"] and not value["task_issues"]):
        raise ValueError("verifiable must agree with grading_issues and task_issues")
    if not isinstance(value.get("summary"), str) or not isinstance(value.get("revision_brief"), str):
        raise ValueError("summary and revision_brief must be strings")
    if not isinstance(value.get("verifiability_findings"), list) or not isinstance(value.get("difficulty_findings"), list):
        raise ValueError("finding fields must be arrays")
    if not value["difficulty_findings"]:
        raise ValueError("at least one evidence-based difficulty finding is required")
    return value
