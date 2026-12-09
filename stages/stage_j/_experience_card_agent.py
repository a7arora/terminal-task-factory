"""Bounded, read-only Stage I agent that distills a completed run into one card."""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any, Callable

from memory.experience_memory import get_card, list_card_previews, memory_path, persist_card, search_cards
from infra.glm_accounting_proxy import GLMAccountingProxy, GLMUsageMeter
from infra.agent_timer import AgentTimer
from infra.async_bridge import run_async_sync
from infra.model_output_logging import record_anthropic_output
from infra.json_repair_agent import repair_json_output
from infra.json_response import parse_json_object_response
from infra.backends.claude.provider_config import GLM_CLAUDE_CODE_MODEL, glm_claude_code_env, glm_upstream_config
from infra.pipeline_limits import model_token_limit, warning_threshold_fraction
from infra.pipeline_limits import agent_limits
from infra.backends import AgentSpec
from infra.backends.claude import ClaudeConversation, create_mcp_server, sdk_tool
from infra.tool_call_logging import append_tool_call_markdown, log_tool_call


def _json_from_text(text: str) -> Any:
    return parse_json_object_response(text, source='Stage J response')


TEXT_SUFFIXES = {".json", ".jsonl", ".md", ".txt", ".py", ".sh", ".yaml", ".yml", ".csv", ".toml", ".ini"}
NEVER_READ_NAMES = {".env", ".env.local", "credentials.json", "secrets.json"}


class ExperienceCardAgent:
    def __init__(
        self, output_dir: Path, run_root: Path, memory_file: str | Path | None, *,
        max_cost_usd: float | None = None, timeout_seconds: int | None = None,
        proposal_validator: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        limits = agent_limits("J", "experience_card_distiller")
        self.output_dir = output_dir
        self.run_root = run_root.resolve()
        self.memory_file = memory_path(memory_file)
        self.max_cost_usd = float(limits["cost_limit_usd"] if max_cost_usd is None else max_cost_usd)
        self.timeout_seconds = int(limits["time_limit_seconds"] if timeout_seconds is None else timeout_seconds)
        self.proposal_validator = proposal_validator
        self.progress = progress

    def run(self, prompt: str) -> dict[str, Any]:
        timer = AgentTimer()
        return run_async_sync(lambda: self._run(prompt, timer), self.timeout_seconds + 30,
                              agent_timer=timer)

    async def _run(self, prompt: str, timer: AgentTimer) -> dict[str, Any]:
        started = timer.started_at
        calls = 0
        events: list[dict[str, Any]] = []
        model_turn = 0
        final_text = ""
        result_text = ""
        result_data: dict[str, Any] = {}
        error: str | None = None
        self.output_dir.mkdir(parents=True, exist_ok=True)
        upstream, api_key = glm_upstream_config()
        meter = GLMUsageMeter(max_cost_usd=self.max_cost_usd, phase="stage_j_experience_distillation")

        def safe_artifact_path(relative: str) -> Path:
            rel = Path(relative)
            if rel.is_absolute() or ".." in rel.parts or not rel.parts:
                raise ValueError("artifact path must be relative and stay inside this run")
            target = self.run_root.joinpath(rel)
            resolved = target.resolve()
            if resolved != self.run_root and self.run_root not in resolved.parents:
                raise ValueError("artifact path escapes the completed run")
            if any(part.is_symlink() for part in [target, *target.parents] if part != self.run_root):
                raise ValueError("symlinks are not readable through the artifact tool")
            return resolved

        @sdk_tool("list_run_artifacts", "List pipeline artifacts in the completed task run. This is read-only; inspect report and index files first, then open relevant evidence.", {"prefix": str, "offset": int, "limit": int})
        async def list_run_artifacts(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            prefix = str(args.get("prefix", "")).strip("/")
            offset = max(0, int(args.get("offset", 0)))
            limit = max(1, min(200, int(args.get("limit", 100))))
            base = safe_artifact_path(prefix) if prefix else self.run_root
            if not base.exists() or not base.is_dir():
                raise ValueError("artifact prefix is not a directory in this run")
            files = []
            for path in sorted(base.rglob("*")):
                if not path.is_file() or path.is_symlink():
                    continue
                if any(part in {".git", "node_modules", ".venv"} for part in path.parts):
                    continue
                if path.name.casefold() in NEVER_READ_NAMES:
                    continue
                relative = path.relative_to(self.run_root).as_posix()
                files.append({
                    "path": relative,
                    "size_bytes": path.stat().st_size,
                    "readable_text": path.suffix.lower() in TEXT_SUFFIXES and path.stat().st_size <= 8_000_000,
                })
            page = files[offset:offset + limit]
            value = {"total": len(files), "offset": offset, "limit": limit, "files": page}
            events.append({"tool": "list_run_artifacts", "input": args, "output": value, "server": "taskforge_experience_distiller"})
            self._record_tool("taskforge_experience_distiller", "list_run_artifacts", args, value, calls)
            return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}

        @sdk_tool("read_run_artifact", "Read a bounded portion of a text artifact under the completed run root. Paths are relative to the run root; binary files and secrets are not available.", {"path": str, "offset_chars": int, "max_chars": int})
        async def read_run_artifact(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            path = safe_artifact_path(str(args.get("path", "")))
            if path.name.casefold() in NEVER_READ_NAMES or path.suffix.lower() not in TEXT_SUFFIXES:
                raise ValueError("only non-secret text artifacts can be read")
            if not path.is_file() or path.stat().st_size > 8_000_000:
                raise ValueError("artifact is missing or larger than the read limit")
            text = path.read_text(encoding="utf-8", errors="replace")
            offset = max(0, int(args.get("offset_chars", 0)))
            maximum = max(1, min(24_000, int(args.get("max_chars", 12_000))))
            excerpt = text[offset:offset + maximum]
            value = {"path": str(args.get("path")), "total_chars": len(text), "offset_chars": offset, "excerpt": excerpt}
            events.append({"tool": "read_run_artifact", "input": args, "output": value, "server": "taskforge_experience_distiller"})
            self._record_tool("taskforge_experience_distiller", "read_run_artifact", args, value, calls)
            return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}

        @sdk_tool("list_experience_card_previews", "Browse all previous task titles and short design lessons, including other topics. Page through the full index; use get_experience_card to inspect a selected card.", {"offset": int, "limit": int})
        async def card_previews(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            value = list_card_previews(self.memory_file, offset=int(args.get("offset", 0)), limit=int(args.get("limit", 100)))
            events.append({"tool": "list_experience_card_previews", "input": args, "output": value, "server": "experience_memory"})
            self._record_tool("experience_memory", "list_experience_card_previews", args, value, calls)
            return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}

        @sdk_tool("search_experience_cards", "Search experience cards across same-topic and cross-topic tasks by concept text and reusable reasoning behaviors.", {"query": str, "category": str, "subcategory": str, "behaviors": list, "limit": int, "cross_topic": bool})
        async def card_search(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            cards = search_cards(
                self.memory_file, category=args.get("category") or None,
                subcategory=args.get("subcategory") or None,
                behaviors=args.get("behaviors") or [], query=args.get("query") or None,
                limit=int(args.get("limit", 5)), cross_topic=bool(args.get("cross_topic", True)),
            )
            value = {"cards": cards}
            events.append({"tool": "search_experience_cards", "input": args, "output": value, "server": "experience_memory"})
            self._record_tool("experience_memory", "search_experience_cards", args, value, calls)
            return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}

        @sdk_tool("get_experience_card", "Read the full contents of one selected prior experience card.", {"card_id": str})
        async def card_get(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            card = get_card(self.memory_file, str(args.get("card_id", "")))
            events.append({"tool": "get_experience_card", "input": args, "output": card, "server": "experience_memory"})
            self._record_tool("experience_memory", "get_experience_card", args, card, calls)
            return {"content": [{"type": "text", "text": json.dumps(card, ensure_ascii=False)}]}

        @sdk_tool("budget_status", "Show estimated spend and remaining budget for card distillation.", {})
        async def budget_status(_: dict[str, Any]) -> dict[str, Any]:
            status = meter.status()
            self._record_tool("taskforge_experience_distiller", "budget_status", {}, status, calls + 1)
            return {"content": [{"type": "text", "text": json.dumps(status)}]}

        server = create_mcp_server(
            name="taskforge_experience_distiller", version="1.0.0",
            tools=[list_run_artifacts, read_run_artifact, card_previews, card_search, card_get, budget_status],
        )
        try:
            with GLMAccountingProxy(
                upstream, api_key, meter, request_deadline_seconds=self.timeout_seconds,
                agent_timer=timer,
                warning_after_cost_usd=self.max_cost_usd * warning_threshold_fraction(),
                warning_after_seconds=self.timeout_seconds * warning_threshold_fraction(),
                warning_time_limit_seconds=self.timeout_seconds,
                started_at=started,
            ) as proxy:
                spec = AgentSpec(
                    role_instructions=(
                        "You are a careful evidence distiller for TaskForge. Inspect the completed run through the supplied read-only MCP tools. "
                        "Use card previews from all topics and inspect selected cards. Do not use shell, filesystem, network, or tools other than these MCP tools. "
                        f"There is no fixed tool-call limit; work within the ${self.max_cost_usd:.2f} cost cap and {self.timeout_seconds // 60}-minute time limit. Return only the required card JSON."
                    ),
                    model=GLM_CLAUDE_CODE_MODEL,
                    working_directory=self.output_dir,
                    mcp_servers={"taskforge_experience_distiller": server},
                    allowed_tools=(
                        "mcp__taskforge_experience_distiller__list_run_artifacts",
                        "mcp__taskforge_experience_distiller__read_run_artifact",
                        "mcp__taskforge_experience_distiller__list_experience_card_previews",
                        "mcp__taskforge_experience_distiller__search_experience_cards",
                        "mcp__taskforge_experience_distiller__get_experience_card",
                        "mcp__taskforge_experience_distiller__budget_status",
                    ),
                    permission_mode="dontAsk", setting_sources=(), strict_mcp_config=True,
                    max_turns=None, max_budget_usd=None,
                    environment=glm_claude_code_env(proxy_url=proxy.base_url, max_output_tokens=model_token_limit("J", "experience_card_distiller")),
                )

                async def drive() -> None:
                    nonlocal final_text, result_text, result_data, error, model_turn
                    async with ClaudeConversation(spec) as client:
                        await client.send(prompt)
                        async for message in client.receive():
                            if message.kind == "assistant":
                                model_turn += 1
                                usage = message.data.get("usage") or {}
                                model_output = record_anthropic_output(
                                    model=GLM_CLAUDE_CODE_MODEL, stage="J",
                                    call_index=model_turn,
                                    response={"content": list(message.blocks), "usage": usage},
                                    path=self.output_dir / "model-outputs.jsonl",
                                    source="claude_agent_sdk_assistant_message",
                                )
                                for block in message.blocks:
                                    if block["type"] == "tool_use":
                                        final_text += ""
                                    elif block["type"] == "text":
                                        final_text += block["text"]
                            elif message.kind == "result":
                                result_text = message.data.get("result") or final_text
                                result_data = {
                                    "session_id": message.data.get("session_id"),
                                    "num_turns": message.data.get("num_turns"),
                                    "is_error": message.data.get("is_error", False),
                                    "errors": message.data.get("errors"),
                                }
                                if result_data["is_error"]:
                                    error = str(result_data["errors"] or "experience distiller failed")

                while True:
                    try:
                        await timer.wait_for(drive(), self.timeout_seconds)
                    except Exception:
                        if not proxy.consume_agent_restart_request():
                            raise
                        final_text = result_text = ""
                        result_data = error = None
                        model_turn = 0
                        continue
                    if not proxy.consume_agent_restart_request():
                        break
                    final_text = result_text = ""
                    result_data = error = None
                    model_turn = 0
        except TimeoutError:
            error = f"experience distiller exceeded {self.timeout_seconds} seconds"
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"

        json_repair = None
        if error is None:
            try:
                proposal = _validate_proposal_text(result_text, self.proposal_validator)
            except Exception as exc:
                result_text, proposal, json_repair = await repair_json_output(
                    stage="Stage J", original_prompt=prompt, invalid_output=result_text,
                    validation_error=f"{type(exc).__name__}: {exc}",
                    validator=lambda text: _validate_proposal_text(text, self.proposal_validator),
                    output_dir=self.output_dir / "json-repair-agent", progress=self.progress,
                )
        else:
            proposal = None
        result = {
            "status": "completed" if error is None else "failed",
            "proposal": proposal,
            "error": error,
            "model": GLM_CLAUDE_CODE_MODEL,
            "harness": "claude-agent-sdk",
            "elapsed_seconds": timer.elapsed_seconds(),
            "wall_elapsed_seconds": time.monotonic() - started,
            "time_limit_seconds": self.timeout_seconds,
            "max_cost_usd": self.max_cost_usd,
            "estimated_glm_cost_usd": meter.status().get("estimated_spent_usd"),
            "glm_accounting": meter.status(),
            "glm_upstream_retry_events": list(proxy.upstream_retry_events) if "proxy" in locals() else [],
            "glm_agent_recovery_events": list(proxy.agent_recovery_events) if "proxy" in locals() else [],
            "usage_recovery_events": list(proxy.usage_recovery_events) if "proxy" in locals() else [],
            "mcp_tool_calls": events,
            "tool_call_count": calls,
            "json_repair_agent": json_repair,
            "model_outputs_transcript": str((self.output_dir / "model-outputs.jsonl").resolve()),
            "warning_events": list(proxy.warning_events) if "proxy" in locals() else [],
            "agent_result": result_data,
        }
        (self.output_dir / "result.json").write_text(json.dumps(result, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
        return result

    def _record_tool(self, server: str, tool: str, inputs: Any, outputs: Any, number: int) -> None:
        log_tool_call(self.progress, "J", server, tool)
        append_tool_call_markdown(
            self.output_dir / "tool_calls.md", server=server, tool=tool,
            inputs=inputs, outputs=outputs, call_number=number,
        )


def _require_object(text: str) -> dict[str, Any]:
    value = _json_from_text(text)
    if not isinstance(value, dict):
        raise ValueError("response must be a JSON object")
    return value


def _validate_proposal_text(
    text: str, validator: Callable[[dict[str, Any]], dict[str, Any]] | None,
) -> dict[str, Any]:
    proposal = _require_object(text)
    return validator(proposal) if validator is not None else proposal
