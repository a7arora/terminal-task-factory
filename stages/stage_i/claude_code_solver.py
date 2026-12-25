"""Claude Code agent loop routed to GLM, with solver actions bridged to Docker."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Callable

from infra.backends.claude.provider_config import GLM_CLAUDE_CODE_MODEL, glm_claude_code_env, glm_upstream_config
from infra.pipeline_limits import model_token_limit, warning_threshold_fraction
from infra.agent_timer import AgentTimer
from infra.glm_accounting_proxy import GLMAccountingProxy, GLMUsageMeter
from infra.model_output_logging import record_anthropic_output
from infra.backends import AgentSpec
from infra.backends.claude import ClaudeConversation, create_mcp_server, sdk_tool
from infra.tool_call_logging import append_tool_call_markdown, log_tool_call
from workflows.submission import resolve_finish_files

class ClaudeCodeSolverAgent:
    def __init__(self, output_dir: Path, sandbox: Any, *, timeout_seconds: int,
                 max_budget_usd: float, max_turns: int | None = None,
                 progress: Callable[[dict[str, Any]], None] | None = None):
        self.output_dir = output_dir
        self.sandbox = sandbox
        self.timeout_seconds = timeout_seconds
        self.max_budget_usd = max_budget_usd
        self.max_turns = max_turns
        self.progress = progress

    def run(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        return asyncio.run(self._run(system_prompt, user_prompt))

    async def _run(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        timer = AgentTimer()
        started = timer.started_at
        calls = 0
        finish: dict[str, Any] | None = None
        abandon_reason: str | None = None
        error: str | None = None
        timed_out = False
        transcript: list[dict[str, Any]] = []
        assistant_turn_usages: list[dict[str, Any]] = []
        self.output_dir.mkdir(parents=True, exist_ok=True)

        @sdk_tool("code_exec", "Run a bounded shell command inside the network-disabled Docker workspace.", {"type": "object", "properties": {"cmd": {"type": "string"},
                  "persistent_background": {"type": "boolean"}}, "required": ["cmd"]})
        async def code_exec(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            remaining = timer.remaining_seconds(self.timeout_seconds) or 0.0
            command = str(args.get("cmd", ""))
            if self.progress:
                log_tool_call(self.progress, "I/solver", "taskforge_solver", "code_exec")
            if remaining <= 0:
                result = {"returncode": None, "stdout": "", "stderr": "solver time limit reached", "timed_out": True}
            else:
                command_timeout = max(1, min(600, int(remaining)))
                result = self.sandbox.execute(command, command_timeout, persistent_background=True) if args.get("persistent_background") is True else self.sandbox.execute(command, command_timeout)
            append_tool_call_markdown(self.output_dir / "tool_calls.md", server="taskforge_solver",
                                      tool="code_exec", inputs=args, outputs=result, call_number=calls)
            return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}

        @sdk_tool("time_remaining", "Check elapsed and remaining wall-clock time for this solver attempt.", {})
        async def time_remaining_tool(_: dict[str, Any]) -> dict[str, Any]:
            elapsed = timer.elapsed_seconds()
            remaining = timer.remaining_seconds(self.timeout_seconds) or 0.0
            status = {
                "time_limit_seconds": self.timeout_seconds,
                "elapsed_seconds": round(elapsed, 1),
                "remaining_seconds": round(remaining, 1),
                "remaining_minutes": round(remaining / 60, 2),
                "time_limit_reached": remaining <= 0,
            }
            if self.progress:
                log_tool_call(self.progress, "I/solver", "taskforge_solver", "time_remaining")
            append_tool_call_markdown(self.output_dir / "tool_calls.md", server="taskforge_solver",
                                      tool="time_remaining", inputs={}, outputs=status, call_number=calls + 1)
            return {"content": [{"type": "text", "text": json.dumps(status, ensure_ascii=False)}]}

        @sdk_tool("finish", "Submit completed files under /workspace/deliverable.", {"summary": str, "files": list})
        async def finish_tool(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal finish
            summary, files = args.get("summary"), args.get("files")
            if not isinstance(summary, str) or not summary.strip() or not isinstance(files, list) or not files:
                return {"content": [{"type": "text", "text": "finish needs a summary and at least one file"}], "isError": True}
            try:
                paths = [str(path) for path in resolve_finish_files(self.sandbox.workspace, files)]
            except ValueError as exc:
                return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
            finish = {"summary": summary, "files": paths}
            if self.progress:
                log_tool_call(self.progress, "I/solver", "taskforge_solver", "finish")
            append_tool_call_markdown(self.output_dir / "tool_calls.md", server="taskforge_solver",
                                      tool="finish", inputs=args, outputs="Deliverables accepted.", call_number=calls + 1)
            return {"content": [{"type": "text", "text": "Deliverables accepted."}]}

        @sdk_tool("abandon", "Stop only when a required input is missing or the task cannot be completed.", {"reason": str})
        async def abandon_tool(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal abandon_reason
            abandon_reason = str(args.get("reason", ""))
            if self.progress:
                log_tool_call(self.progress, "I/solver", "taskforge_solver", "abandon")
            append_tool_call_markdown(self.output_dir / "tool_calls.md", server="taskforge_solver",
                                      tool="abandon", inputs=args, outputs=f"Stopped: {abandon_reason}", call_number=calls + 1)
            return {"content": [{"type": "text", "text": f"Stopped: {abandon_reason}"}]}

        server = create_mcp_server(
            name="taskforge_solver", version="1.0.0",
            tools=[code_exec, time_remaining_tool, finish_tool, abandon_tool],
        )
        result_data: dict[str, Any] = {}
        tool_names_by_call_id: dict[str, str] = {}
        upstream, api_key = glm_upstream_config()
        meter = GLMUsageMeter(max_cost_usd=self.max_budget_usd, phase="solver")
        proxy = GLMAccountingProxy(
            upstream, api_key, meter, request_deadline_seconds=self.timeout_seconds,
            agent_timer=timer,
            warning_after_cost_usd=self.max_budget_usd * warning_threshold_fraction(),
            warning_after_seconds=self.timeout_seconds * warning_threshold_fraction(),
            warning_time_limit_seconds=self.timeout_seconds,
            started_at=started,
            trace_path=self.output_dir / "model-wire-trace.jsonl",
        )
        try:
            with proxy:
                spec = AgentSpec(
                    role_instructions=(system_prompt + f" There is no fixed tool-call limit; work within this solver trial's cost and {self.timeout_seconds // 3600}-hour time limits."),
                    model=GLM_CLAUDE_CODE_MODEL,
                    working_directory=self.sandbox.workspace,
                    mcp_servers={"taskforge_solver": server},
                    allowed_tools=("mcp__taskforge_solver__code_exec", "mcp__taskforge_solver__time_remaining",
                                   "mcp__taskforge_solver__finish", "mcp__taskforge_solver__abandon"),
                    permission_mode="dontAsk", setting_sources=(), strict_mcp_config=True,
                    max_turns=self.max_turns, max_budget_usd=None,
                    environment=glm_claude_code_env(proxy_url=proxy.base_url, max_output_tokens=model_token_limit("I", "solver")),
                    confinement={"sandbox": self.sandbox},
                )
                async def drive_agent() -> None:
                    nonlocal error, result_data
                    async with ClaudeConversation(spec) as client:
                        await client.send(user_prompt)
                        async for message in client.receive():
                            if message.kind == "assistant":
                                usage = message.data.get("usage")
                                if isinstance(usage, dict):
                                    assistant_turn_usages.append(usage)
                                    transcript.append({"type": "model_usage", "usage": usage})
                                model_output = record_anthropic_output(
                                    model=GLM_CLAUDE_CODE_MODEL, stage="I/solver",
                                    call_index=len(assistant_turn_usages),
                                    response={"content": list(message.blocks), "usage": usage or {},
                                              "stop_reason": message.data.get("stop_reason")},
                                    path=self.output_dir / "model-outputs.jsonl",
                                    source="claude_agent_sdk_assistant_message",
                                )
                                transcript.append(model_output)
                                for block in message.blocks:
                                    if block["type"] == "tool_use":
                                        tool_names_by_call_id[block["id"]] = block["name"]
                                        transcript.append({"type": "tool_request", "call_id": block["id"],
                                                           "name": block["name"], "input": block["input"]})
                                    elif block["type"] == "text":
                                        transcript.append({"type": "assistant_text", "text": block["text"]})
                            elif message.kind == "user":
                                for block in message.blocks:
                                    if block["type"] == "tool_result":
                                        raw_content = block["content"]
                                        if isinstance(raw_content, list):
                                            text_content = "\n".join(
                                                item.get("text", "") for item in raw_content
                                                if isinstance(item, dict) and isinstance(item.get("text"), str)
                                            )
                                        else:
                                            text_content = raw_content if isinstance(raw_content, str) else ""
                                        try:
                                            tool_result = json.loads(text_content)
                                        except (json.JSONDecodeError, TypeError):
                                            tool_result = {"text": text_content}
                                        transcript.append({
                                            "type": "tool_result", "call_id": block["tool_use_id"],
                                            "name": tool_names_by_call_id.get(block["tool_use_id"]),
                                            "result": tool_result, "is_error": block["is_error"],
                                        })
                            elif message.kind == "result":
                                result_data = {
                                    "session_id": message.data.get("session_id"),
                                    "num_turns": message.data.get("num_turns"),
                                    "sdk_total_cost_usd_untrusted": message.data.get("total_cost_usd"),
                                    "usage": message.data.get("usage"),
                                    "assistant_turn_usages": assistant_turn_usages,
                                    "model_usage": message.data.get("model_usage"),
                                    "is_error": message.data.get("is_error", False),
                                    "errors": message.data.get("errors"),
                                    "glm_accounting": meter.status(),
                                }
                                if self.progress:
                                    budget_status = meter.status()
                                    spent = budget_status["estimated_spent_usd"]
                                    remaining = budget_status["estimated_remaining_usd"]
                                    self.progress({
                                        "stage": "K/GLM", "state": "working",
                                        "message": (f"GLM estimated spend ${spent:.4f}; remaining ${remaining:.4f}"
                                                    if spent is not None else "GLM provider usage unavailable"),
                                    })
                                if result_data["is_error"]:
                                    error = str(result_data["errors"] or "Claude Code agent failed")
                while True:
                    try:
                        await timer.wait_for(drive_agent(), self.timeout_seconds)
                    except Exception:
                        if not proxy.consume_agent_restart_request():
                            raise
                        error = None
                        result_data = None
                        continue
                    if not proxy.consume_agent_restart_request():
                        break
                    error = None
                    result_data = None
        except TimeoutError:
            timed_out = True
            error = f"Claude Code solver exceeded {self.timeout_seconds}s"
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        finally:
            sandbox_info = self.sandbox.session_info
            stopped = self.sandbox.session_stop
            (self.output_dir / "tool-transcript.json").write_text(json.dumps(transcript, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        accounting = meter.status()
        cost = accounting["estimated_spent_usd"]
        result = {
            "status": "solved" if finish else "abandoned" if abandon_reason else "failed",
            "model": GLM_CLAUDE_CODE_MODEL, "harness": "claude-agent-sdk", "elapsed_seconds": timer.elapsed_seconds(),
            "wall_elapsed_seconds": time.monotonic() - started,
            "time_limit_seconds": self.timeout_seconds, "tool_calls": calls, "finish": finish,
            "abandon_reason": abandon_reason, "error": error, "timed_out": timed_out,
            "estimated_glm_cost_usd": cost,
            "usage": result_data.get("usage"), "model_usage": result_data.get("model_usage"),
            "glm_accounting": accounting,
            "glm_rate_limit_events": list(proxy.rate_limit_events),
            "glm_rate_limit_failure": any(event.get("exhausted") for event in proxy.rate_limit_events),
            "glm_upstream_retry_events": list(proxy.upstream_retry_events),
            "glm_agent_recovery_events": list(proxy.agent_recovery_events),
            "usage_recovery_events": list(proxy.usage_recovery_events),
            "warning_events": list(proxy.warning_events),
            "assistant_turn_usage_count": len(assistant_turn_usages),
            "usage_tracking_source": "zai_final_response_usage_via_local_proxy",
            "agent_result": result_data, "sandbox": locals().get("sandbox_info"), "sandbox_stop": stopped,
            "transcript": str((self.output_dir / "tool-transcript.json").resolve()),
            "model_outputs_transcript": str((self.output_dir / "model-outputs.jsonl").resolve()),
            "model_wire_trace": str((self.output_dir / "model-wire-trace.jsonl").resolve()),
        }
        (self.output_dir / "result.json").write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return result
