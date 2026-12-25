"""Shared bounded Claude Code runner for the GLM-backed authoring stages."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Awaitable, Callable
from infra.tool_call_logging import append_tool_call_markdown, log_tool_call
from infra.model_output_logging import record_anthropic_output
from infra.validation_diagnostics import wire_stop_reason

from .glm_accounting_proxy import GLMAccountingProxy, GLMUsageMeter
from .agent_timer import AgentTimer
from infra.backends import AgentSpec
from infra.backends.claude import ClaudeConversation, create_mcp_server, sdk_tool
from infra.backends.claude.provider_config import (
    GLM_CLAUDE_CODE_MODEL, glm_claude_code_env, glm_upstream_config,
)
from infra.pipeline_limits import agent_limits, warning_threshold_fraction
from infra.benchmark_paper_reader import (
    PAPER_AGENT_INSTRUCTION,
    paper_tool_definition,
    read_benchmark_paper_section,
)

_REVIEW_LIMITS = agent_limits("C", "idea_review")
REVIEW_COST_LIMIT_USD = _REVIEW_LIMITS["cost_limit_usd"]
REVIEW_TIME_LIMIT_SECONDS = _REVIEW_LIMITS["time_limit_seconds"]
REVIEW_URGENT_COST_THRESHOLD_USD = _REVIEW_LIMITS["urgent_tool_cutoff_cost_usd"]
REVIEW_URGENT_ELAPSED_THRESHOLD_SECONDS = _REVIEW_LIMITS["urgent_tool_cutoff_seconds"]
REVIEW_WARNING_COST_THRESHOLD_USD = REVIEW_COST_LIMIT_USD * warning_threshold_fraction()
REVIEW_WARNING_ELAPSED_THRESHOLD_SECONDS = REVIEW_TIME_LIMIT_SECONDS * warning_threshold_fraction()


def _phase_label(phase: str) -> str:
    normalized = phase.strip().lower()
    if normalized.startswith("stage_") and len(normalized) == 7:
        return f"Stage {normalized[-1].upper()}"
    return phase


def _tool_input_types(schema: dict[str, Any]) -> dict[str, type]:
    types = {"string": str, "integer": int, "number": float, "boolean": bool, "array": list, "object": dict}
    return {name: types.get(value.get("type"), dict) for name, value in schema.get("properties", {}).items()}


class BoundedAuthoringAgent:
    """One capped authoring attempt; repeated repair calls share its same meter/deadline."""

    def __init__(self, output_dir: Path, phase: str, *, max_cost_usd: float,
                 timeout_seconds: int | None, max_output_tokens: int,
                 max_tool_calls: int | None = None,
                 reasoning_effort: str | None = None,
                 mcp_server_name: str = "taskforge_authoring",
                 urgent_after_cost_usd: float | None = None,
                 urgent_after_seconds: int | None = None,
                 progress: Callable[[dict[str, Any]], None] | None = None,
                 include_benchmark_paper: bool = True,
                 resume_session_id: str | None = None, working_directory: Path | None = None,
                 confinement: dict[str, Any] | None = None):
        self.output_dir = output_dir
        self.resume_session_id = resume_session_id
        self.working_directory = working_directory or output_dir
        self.confinement = confinement or {}
        self.phase = phase
        self.max_cost_usd = max_cost_usd
        self.timeout_seconds = timeout_seconds
        self.max_output_tokens = max_output_tokens
        self.max_tool_calls = max_tool_calls
        self.reasoning_effort = reasoning_effort
        self.mcp_server_name = mcp_server_name
        self.urgent_after_cost_usd = urgent_after_cost_usd
        self.urgent_after_seconds = urgent_after_seconds
        self.warning_after_cost_usd = (
            max_cost_usd * warning_threshold_fraction() if max_cost_usd is not None else None
        )
        self.warning_after_seconds = timeout_seconds * warning_threshold_fraction() if timeout_seconds is not None else None
        self.warning_reasons_sent: set[str] = set()
        self.progress = progress
        self.include_benchmark_paper = include_benchmark_paper
        self.agent_timer = AgentTimer()
        self.started = self.agent_timer.started_at
        self.deadline = self.started + timeout_seconds if timeout_seconds is not None else None
        self.meter = GLMUsageMeter(max_cost_usd=max_cost_usd, phase=phase)
        self.tool_calls: list[dict[str, Any]] = []
        self.warning_events: list[dict[str, Any]] = []

    def remaining_time(self) -> float:
        if self.deadline is None:
            return float("inf")
        return self.agent_timer.remaining_seconds(self.timeout_seconds) or 0.0

    def urgency_status(self) -> dict[str, Any] | None:
        status = self.meter.status()
        elapsed = self.agent_timer.elapsed_seconds()
        reasons = []
        spent = status.get("estimated_spent_usd")
        if self.urgent_after_cost_usd is not None and spent is not None and spent >= self.urgent_after_cost_usd:
            reasons.append("cost_threshold_reached")
        if self.urgent_after_seconds is not None and elapsed >= self.urgent_after_seconds:
            reasons.append("time_threshold_reached")
        if not reasons:
            return None
        return {
            "reasons": reasons,
            "estimated_spent_usd": spent,
            "budget_usd": self.max_cost_usd,
            "estimated_remaining_usd": status.get("estimated_remaining_usd"),
            "elapsed_seconds": round(elapsed, 2),
            "remaining_seconds": round(self.remaining_time(), 2),
        }

    async def run(self, prompt: str, system: str,
                  tools: list[dict[str, Any]],
                  handler: Callable[[str, dict[str, Any]], Awaitable[tuple[str, dict[str, Any]]]],
                  *, trace_callback: Callable[[dict[str, Any]], None] | None = None,
                  request_kind: str = "initial_review") -> dict[str, Any]:
        if self.remaining_time() <= 0:
            raise TimeoutError(f"{self.phase} exceeded its {self.timeout_seconds}-second limit")
        self.output_dir.mkdir(parents=True, exist_ok=True)
        upstream, api_key = glm_upstream_config()
        sdk_tools = []
        names = []
        tool_definitions = list(tools)
        if self.include_benchmark_paper and not any(
            str(item.get("name")) == "read_benchmark_paper_section" for item in tool_definitions
        ):
            tool_definitions.append(paper_tool_definition())
        for definition in tool_definitions:
            name, description = str(definition["name"]), str(definition.get("description", ""))
            schema = definition.get("input_schema") or {"type": "object", "properties": {}}
            names.append(name)

            async def invoke(args: dict[str, Any], tool_name: str = name) -> dict[str, Any]:
                if self.max_tool_calls is not None and len(self.tool_calls) >= self.max_tool_calls:
                    raise RuntimeError(f"{self.phase} exceeded its {self.max_tool_calls}-call tool limit")
                call = {"tool": tool_name, "arguments": args}
                self.tool_calls.append(call)
                if trace_callback is not None:
                    initial_server = (
                        "experience_memory" if tool_name in {
                            "get_transferable_lessons", "get_random_transferable_lessons"
                        } else self.mcp_server_name
                    )
                    if tool_name in {"list_operators", "get_operator"}:
                        initial_server = "local_operators"
                    if tool_name == "read_benchmark_paper_section":
                        initial_server = "benchmark_paper"
                    trace_callback({"event": "tool_call_started", "server": initial_server,
                                    "tool": tool_name, "input": args,
                                    "call_number": len(self.tool_calls)})
                urgency = self.urgency_status()
                if urgency is not None:
                    phase_label = _phase_label(self.phase)
                    message = (
                        f"URGENT HOST INSTRUCTION: the {phase_label} research cutoff has been reached "
                        f"({', '.join(urgency['reasons'])}). Do not run this or any other research tool. "
                        f"Spend remaining is {urgency['estimated_remaining_usd']}; "
                        f"time remaining is {urgency['remaining_seconds']:.0f} seconds. "
                        f"Use the evidence already available and generate the complete valid {phase_label} JSON output ASAP."
                    )
                    call.update({"server": "experience_memory", "is_error": True, "output": message,
                                 "blocked_by_budget_cutoff": True})
                    if trace_callback is not None:
                        trace_callback({"event": "tool_call_failed", "server": "experience_memory",
                                        "tool": tool_name, "output": message, "is_error": True,
                                        "blocked_by_budget_cutoff": True})
                    return {"content": [{"type": "text", "text": message}], "isError": True}
                try:
                    if tool_name == "read_benchmark_paper_section":
                        output = json.dumps(
                            read_benchmark_paper_section(
                                args.get("doc_id"), args.get("section_id"),
                            ),
                            ensure_ascii=False,
                        )
                        metadata = {"server": "benchmark_paper", "tool": tool_name}
                    else:
                        output, metadata = await handler(tool_name, args)
                    call.update(metadata)
                    call["output"] = output
                    server_name = str(metadata.get("server") or "MCP")
                    resolved_tool = str(metadata.get("tool") or tool_name)
                    if trace_callback is not None:
                        trace_callback({
                            "event": "tool_call_failed" if metadata.get("is_error") else "tool_call_result",
                            "server": server_name, "tool": resolved_tool, "output": output,
                            "is_error": bool(metadata.get("is_error", False)),
                        })
                    log_tool_call(self.progress, self.phase, server_name, resolved_tool)
                    append_tool_call_markdown(
                        self.output_dir / "tool_calls.md", server=server_name, tool=resolved_tool,
                        inputs=args, outputs=output, call_number=len(self.tool_calls),
                    )
                    return {"content": [{"type": "text", "text": output}]}
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
                    call.update({"is_error": True, "error": error, "output": error})
                    server_name = str(call.get("server") or "MCP")
                    resolved_tool = str(call.get("tool") or tool_name)
                    log_tool_call(self.progress, self.phase, server_name, resolved_tool)
                    if trace_callback is not None:
                        trace_callback({"event": "tool_call_failed", "server": server_name,
                                        "tool": resolved_tool, "output": error})
                    append_tool_call_markdown(
                        self.output_dir / "tool_calls.md", server=server_name,
                        tool=resolved_tool, inputs=args, outputs=error,
                        call_number=len(self.tool_calls),
                    )
                    return {"content": [{"type": "text", "text": f"Tool failed: {type(exc).__name__}: {exc}"}], "isError": True}

            sdk_tools.append(sdk_tool(name, description, _tool_input_types(schema))(invoke))

        @sdk_tool("budget_status", "Show estimated GLM spend and remaining dollar budget for this stage attempt.", {})
        async def budget_status(_: dict[str, Any]) -> dict[str, Any]:
            status = self.meter.status()
            log_tool_call(self.progress, self.phase, self.mcp_server_name, "budget_status")
            append_tool_call_markdown(
                self.output_dir / "tool_calls.md", server=self.mcp_server_name, tool="budget_status",
                inputs={}, outputs=status, call_number=len(self.tool_calls) + 1,
            )
            return {"content": [{"type": "text", "text": json.dumps(status, ensure_ascii=False)}]}

        @sdk_tool("time_remaining", "Show elapsed and remaining wall-clock time for this stage attempt.", {})
        async def time_remaining(_: dict[str, Any]) -> dict[str, Any]:
            status = {
                "elapsed_seconds": round(self.agent_timer.elapsed_seconds(), 2),
                "time_limit_seconds": self.timeout_seconds,
                "remaining_seconds": round(self.remaining_time(), 2) if self.deadline is not None else None,
            }
            log_tool_call(self.progress, self.phase, self.mcp_server_name, "time_remaining")
            append_tool_call_markdown(
                self.output_dir / "tool_calls.md", server=self.mcp_server_name, tool="time_remaining",
                inputs={}, outputs=status, call_number=len(self.tool_calls) + 1,
            )
            return {"content": [{"type": "text", "text": json.dumps(status)}]}

        sdk_tools.extend([budget_status, time_remaining])
        names.extend(["budget_status", "time_remaining"])
        server = create_mcp_server(name=self.mcp_server_name, version="1.0.0", tools=sdk_tools)
        result_text = ""
        assistant_text = ""
        result_data: dict[str, Any] = {}
        model_turn = 0
        response_stop_reason = None
        response_model_turn = None
        response_text_block = ""
        with GLMAccountingProxy(
            upstream, api_key, self.meter,
            request_deadline_seconds=self.timeout_seconds,
            agent_timer=self.agent_timer,
            urgent_after_cost_usd=self.urgent_after_cost_usd,
            urgent_after_seconds=self.urgent_after_seconds,
            started_at=self.started,
            urgent_time_limit_seconds=self.timeout_seconds,
            warning_after_cost_usd=self.warning_after_cost_usd,
            warning_after_seconds=self.warning_after_seconds,
            warning_time_limit_seconds=self.timeout_seconds,
            warning_reasons_sent=self.warning_reasons_sent,
            reasoning_effort=self.reasoning_effort,
            trace_path=self.output_dir / "model-wire-trace.jsonl",
        ) as proxy:
            spec = AgentSpec(
                role_instructions=(
                    f"{system}\n\n{PAPER_AGENT_INSTRUCTION}"
                    if self.include_benchmark_paper else system
                ),
                model=GLM_CLAUDE_CODE_MODEL,
                working_directory=self.working_directory,
                extra_options={"resume": self.resume_session_id} if self.resume_session_id else {},
                confinement=self.confinement,
                mcp_servers={self.mcp_server_name: server},
                allowed_tools=tuple(f"mcp__{self.mcp_server_name}__{name}" for name in names),
                permission_mode="dontAsk", setting_sources=(), strict_mcp_config=True,
                max_turns=None, max_budget_usd=None,
                environment=glm_claude_code_env(
                    proxy_url=proxy.base_url, max_output_tokens=self.max_output_tokens,
                    reasoning_effort=self.reasoning_effort,
                ),
            )

            async def drive() -> None:
                nonlocal result_text, assistant_text, result_data, model_turn, response_stop_reason, response_model_turn, response_text_block
                async with ClaudeConversation(spec) as client:
                    await client.send(prompt)
                    async for message in client.receive():
                        if message.kind == "assistant":
                            model_turn += 1
                            blocks = list(message.blocks)
                            block_types = [str(block.get("type", "unknown")) for block in blocks]
                            if any(block.get("type") == "text" and block.get("text") for block in blocks):
                                response_stop_reason = message.data.get("stop_reason")
                                response_model_turn = model_turn
                                response_text_block = "".join(block.get("text", "") for block in blocks if block.get("type") == "text")
                            usage = message.data.get("usage") or {}
                            model_output = record_anthropic_output(
                                model=GLM_CLAUDE_CODE_MODEL, stage=self.phase,
                                call_index=model_turn,
                                response={"content": blocks, "usage": usage,
                                          "stop_reason": message.data.get("stop_reason")},
                                path=self.output_dir / "model-outputs.jsonl",
                                source="claude_agent_sdk_assistant_message",
                            )
                            if trace_callback is not None:
                                trace_callback({
                                    "event": "model_response", "request_kind": request_kind,
                                    "model_turn": model_turn,
                                    "classification": "tool_call" if "tool_use" in block_types else (
                                        "final_text" if "text" in block_types else "reasoning_or_empty"
                                    ),
                                    "block_types": block_types,
                                    "blocks": blocks,
                                    "model_output": model_output,
                                    "usage": {
                                        "input_tokens": usage.get("input_tokens", 0) if isinstance(usage, dict) else 0,
                                        "output_tokens": usage.get("output_tokens", 0) if isinstance(usage, dict) else 0,
                                        "stop_reason": message.data.get("stop_reason"),
                                    },
                                })
                            for block in message.blocks:
                                if block.get("type") == "text":
                                    assistant_text += block.get("text", "")
                        elif message.kind == "result":
                            result_text = message.data.get("result") or assistant_text
                            result_data = {key: message.data.get(key) for key in
                                           ("session_id", "num_turns", "usage", "model_usage", "is_error", "errors", "terminal_reason")}
                            if result_data.get("is_error"):
                                raise RuntimeError(str(result_data.get("errors") or f"{self.phase} agent failed"))

            while True:
                try:
                    if self.deadline is None:
                        await drive()
                    else:
                        await self.agent_timer.wait_for(drive(), self.timeout_seconds)
                except Exception:
                    if not proxy.consume_agent_restart_request():
                        raise
                    result_text = assistant_text = ""
                    result_data = None
                    model_turn = 0
                    response_stop_reason = response_model_turn = None
                    response_text_block = ""
                    continue
                if not proxy.consume_agent_restart_request():
                    break
                result_text = assistant_text = ""
                result_data = None
                model_turn = 0
                response_stop_reason = response_model_turn = None
                response_text_block = ""
        self.warning_events.extend(proxy.warning_events)
        if response_stop_reason is None:
            response_stop_reason = wire_stop_reason(self.output_dir / "model-wire-trace.jsonl", response_text_block)
        return {
            "text": result_text,
            "response_stop_reason": response_stop_reason,
            "response_model_turn": response_model_turn,
            "agent_result": result_data,
            "session_id": (result_data or {}).get("session_id"),
            "session_working_directory": str(self.working_directory.resolve()),
            "model": GLM_CLAUDE_CODE_MODEL,
            "harness": "claude-agent-sdk",
            "elapsed_seconds": round(self.agent_timer.elapsed_seconds(), 3),
            "time_limit_seconds": self.timeout_seconds,
            "max_cost_usd": self.max_cost_usd,
            "glm_accounting": self.meter.status(),
            "model_outputs_transcript": str((self.output_dir / "model-outputs.jsonl").resolve()),
            "model_wire_trace": str((self.output_dir / "model-wire-trace.jsonl").resolve()),
            "tool_calls": list(self.tool_calls),
            "proxy_rate_limit_events": list(proxy.rate_limit_events),
            "proxy_upstream_retry_events": list(proxy.upstream_retry_events),
            "proxy_agent_recovery_events": list(proxy.agent_recovery_events),
            "usage_recovery_events": list(proxy.usage_recovery_events),
            "urgency_events": list(proxy.urgency_events),
            "warning_events": list(self.warning_events),
        }

