"""GLM-backed Claude Code agent used for bounded Stage I package repair."""
from __future__ import annotations

import asyncio
import json
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from infra.glm_accounting_proxy import GLMAccountingProxy, GLMUsageMeter
from infra.agent_timer import AgentTimer
from infra.model_output_logging import record_anthropic_output
from infra.async_bridge import run_async_sync
from infra.json_repair_agent import repair_json_output
from infra.json_response import parse_json_object_response
from infra.backends.claude.provider_config import GLM_CLAUDE_CODE_MODEL, glm_claude_code_env, glm_upstream_config
from infra.pipeline_limits import model_token_limit, warning_threshold_fraction
from infra.pipeline_limits import agent_limits
from memory.experience_memory import get_card, list_card_previews, memory_path, search_cards
from infra.backends import AgentSpec
from infra.backends.claude import ClaudeConversation, create_mcp_server, sdk_tool
from infra.tool_call_logging import append_tool_call_markdown, log_tool_call
from ..stage_h._generation_claude import _PackageTools, _package_tool_definitions
from ..stage_h._generation_common import ROLE_DIRS, _safe_relative_path, _write_json
from ..stage_h.package_verification import run_package_verification


def _json_from_text(text: str) -> Any:
    return parse_json_object_response(text, source='Stage I repair response')


class RefinementRepairAgent:
    """Run Claude Code on GLM with a repair-specific budget and optional time cap."""

    def __init__(self, output_dir: Path, sandbox: Any, *, max_cost_usd: float | None = None,
                 timeout_seconds: int | None = None,
                 experience_memory_path: str | Path | None = None,
                 progress: Callable[[dict[str, Any]], None] | None = None):
        limits = agent_limits("I", "reviser")
        self.output_dir = output_dir
        self.sandbox = sandbox
        self.max_cost_usd = float(limits["cost_limit_usd"] if max_cost_usd is None else max_cost_usd)
        configured_timeout = limits["time_limit_seconds"] if timeout_seconds is None else timeout_seconds
        self.timeout_seconds = int(configured_timeout) if configured_timeout is not None else None
        self.experience_memory_path = memory_path(experience_memory_path)
        self.progress = progress

    def _package_verifier(self, package_root: Path, purposes: dict[tuple[str, str], str]) -> dict[str, Any]:
        """Run Stage H's full package verifier on a snapshot of the current revision."""
        reports_root = self.output_dir / "package-verification"
        reports_root.mkdir(parents=True, exist_ok=True)
        run_number = 1
        while (reports_root / f"run-{run_number:02d}").exists():
            run_number += 1
        run_root = reports_root / f"run-{run_number:02d}"
        stage_h_output = run_root / "stage-h-output"
        stage_h_output.mkdir(parents=True)
        shutil.copytree(package_root, stage_h_output / "task-package")
        _write_json(stage_h_output / "status.json", {
            "status": "implementation_generated_unverified",
            "stage_h_validation_passed": True,
            "stage_h_validation_errors": [],
        })
        report_path = run_package_verification(
            stage_h_output,
            run_root / "verification",
            stage_label="I reviser check",
        )
        report = json.loads(report_path.read_text(encoding="utf-8"))
        report_relative = report_path.relative_to(reports_root).as_posix()
        markdown_relative = (report_path.parent / "report.md").relative_to(reports_root).as_posix()
        return {
            "status": report.get("status"),
            "automated_status": report.get("automated_status"),
            "summary": report.get("summary"),
            "error": report.get("error"),
            "report_path": f"/workspace/.taskforge-verification/{report_relative}",
            "markdown_report_path": f"/workspace/.taskforge-verification/{markdown_relative}",
            "check_results": [
                {key: check.get(key) for key in ("name", "passed", "error") if key in check}
                for check in report.get("checks", []) if isinstance(check, dict)
            ],
        }

    def _create_package_tools(
        self, *, package_root: Path, verifier: Callable[..., dict[str, Any]],
        transcript: list[dict[str, Any]],
    ) -> list[Any]:
        purposes: dict[tuple[str, str], str] = {}
        manifest_path = package_root / "manifest.json"
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            for item in manifest.get("files", []) if isinstance(manifest, dict) else []:
                if not isinstance(item, dict):
                    continue
                role, package_path = item.get("role"), item.get("path")
                role_root = ROLE_DIRS.get(role)
                if not role_root or not isinstance(package_path, str) or not package_path.startswith(role_root + "/"):
                    continue
                relative = package_path[len(role_root) + 1:]
                try:
                    clean_relative = _safe_relative_path(relative).as_posix()
                except ValueError:
                    continue
                purposes[(role, clean_relative)] = str(item.get("purpose") or "Task-package file.")

        def package_progress(message: str) -> None:
            if self.progress is not None:
                self.progress({"stage": "I/reviser", "state": "working", "message": message})

        package_tools = _PackageTools(
            package_root, purposes, package_progress, verifier, sandbox=self.sandbox,
        )
        python_types = {
            "string": str, "integer": int, "number": float,
            "boolean": bool, "array": list, "object": dict,
        }
        generated = []
        excluded = {
            "code_exec", "list_experience_card_previews", "search_experience_cards", "get_experience_card",
        }
        for definition in _package_tool_definitions():
            name = definition["name"]
            if name in excluded:
                continue
            properties = definition["input_schema"].get("properties", {})
            input_types = {
                key: python_types.get(value.get("type"), dict)
                for key, value in properties.items()
            }

            def make_handler(tool_name: str):
                @sdk_tool(tool_name, next(item["description"] for item in _package_tool_definitions()
                                           if item["name"] == tool_name), input_types)
                async def handle(args: dict[str, Any]) -> dict[str, Any]:
                    try:
                        result = await asyncio.to_thread(package_tools.call, tool_name, args)
                        error = False
                    except Exception as exc:
                        result = {"error": f"{type(exc).__name__}: {exc}"}
                        error = True
                    transcript.append({
                        "type": "tool_result", "name": tool_name,
                        "input": args, "result": result, "is_error": error,
                    })
                    return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                            "isError": error}
                return handle

            generated.append(make_handler(name))
        return generated

    def run(self, prompt: str) -> dict[str, Any]:
        outer_timeout = self.timeout_seconds + 30 if self.timeout_seconds is not None else None
        timer = AgentTimer()
        return run_async_sync(lambda: self._run(prompt, timer), outer_timeout,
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
        meter = GLMUsageMeter(max_cost_usd=self.max_cost_usd, phase="stage_i_repair")

        @sdk_tool("code_exec", "Run a bounded shell command in the isolated Stage I repair workspace.", {"cmd": str})
        async def code_exec(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            command = str(args.get("cmd", ""))
            remaining = timer.remaining_seconds(self.timeout_seconds)
            if remaining is not None and remaining <= 0:
                result = {"returncode": None, "stdout": "", "stderr": "repair time limit reached", "timed_out": True}
            else:
                if self.progress:
                    log_tool_call(self.progress, "I/reviser", "taskforge_stage_i_repair", "code_exec")
                command_timeout = 600 if remaining is None else max(1, min(600, int(remaining)))
                result = self.sandbox.execute(command, command_timeout)
            transcript.append({"type": "tool_result", "name": "code_exec", "input": args, "result": result})
            append_tool_call_markdown(self.output_dir / "tool_calls.md", server="taskforge_stage_i_repair",
                                      tool="code_exec", inputs=args, outputs=result, call_number=calls)
            return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}

        @sdk_tool("budget_status", "Show estimated GLM spend and remaining budget for this repair attempt.", {})
        async def budget_status(_: dict[str, Any]) -> dict[str, Any]:
            status = meter.status()
            transcript.append({"type": "tool_result", "name": "budget_status", "result": status})
            if self.progress:
                log_tool_call(self.progress, "I/reviser", "taskforge_stage_i_repair", "budget_status")
            append_tool_call_markdown(self.output_dir / "tool_calls.md", server="taskforge_stage_i_repair",
                                      tool="budget_status", inputs={}, outputs=status, call_number=calls + 1)
            return {"content": [{"type": "text", "text": json.dumps(status, ensure_ascii=False)}]}

        @sdk_tool("time_remaining", "Show elapsed and remaining time for this repair attempt.", {})
        async def time_remaining(_: dict[str, Any]) -> dict[str, Any]:
            status = {
                "elapsed_seconds": round(timer.elapsed_seconds(), 2),
                "time_limit_seconds": self.timeout_seconds,
                "remaining_seconds": (
                    round(timer.remaining_seconds(self.timeout_seconds), 2)
                    if self.timeout_seconds is not None else None
                ),
            }
            transcript.append({"type": "tool_result", "name": "time_remaining", "result": status})
            if self.progress:
                log_tool_call(self.progress, "I/reviser", "taskforge_stage_i_repair", "time_remaining")
            return {"content": [{"type": "text", "text": json.dumps(status)}]}

        @sdk_tool("list_experience_card_previews", "Browse all prior task titles, descriptions, and short design lessons across topics. Page through the index before selecting cards.", {"offset": int, "limit": int})
        async def card_previews(args: dict[str, Any]) -> dict[str, Any]:
            value = list_card_previews(self.experience_memory_path, offset=int(args.get("offset", 0)), limit=int(args.get("limit", 100)))
            transcript.append({"type": "tool_result", "name": "list_experience_card_previews", "input": args, "result_count": len(value["cards"])})
            if self.progress:
                log_tool_call(self.progress, "I/reviser", "experience_memory", "list_experience_card_previews")
            append_tool_call_markdown(self.output_dir / "tool_calls.md", server="experience_memory",
                                      tool="list_experience_card_previews", inputs=args, outputs=value, call_number=calls + 1)
            return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}

        @sdk_tool("search_experience_cards", "Find transferable task-design lessons by topic, concept, or behavior. Cross-topic cards are included by default.", {"category": str, "subcategory": str, "behaviors": list, "query": str, "limit": int, "cross_topic": bool})
        async def card_search(args: dict[str, Any]) -> dict[str, Any]:
            cards = search_cards(self.experience_memory_path, category=args.get("category") or None,
                subcategory=args.get("subcategory") or None, behaviors=args.get("behaviors") or [],
                query=args.get("query") or None, limit=int(args.get("limit", 5)),
                cross_topic=bool(args.get("cross_topic", True)))
            transcript.append({"type": "tool_result", "name": "search_experience_cards", "input": args, "card_ids": [x["card_id"] for x in cards]})
            if self.progress:
                log_tool_call(self.progress, "I/reviser", "experience_memory", "search_experience_cards")
            append_tool_call_markdown(self.output_dir / "tool_calls.md", server="experience_memory",
                                      tool="search_experience_cards", inputs=args, outputs=cards, call_number=calls + 1)
            return {"content": [{"type": "text", "text": json.dumps({"cards": cards}, ensure_ascii=False)}]}

        @sdk_tool("get_experience_card", "Read the complete contents of one selected prior experience card.", {"card_id": str})
        async def card_get(args: dict[str, Any]) -> dict[str, Any]:
            card = get_card(self.experience_memory_path, str(args.get("card_id", "")))
            transcript.append({"type": "tool_result", "name": "get_experience_card", "card_id": card["card_id"]})
            if self.progress:
                log_tool_call(self.progress, "I/reviser", "experience_memory", "get_experience_card")
            append_tool_call_markdown(self.output_dir / "tool_calls.md", server="experience_memory",
                                      tool="get_experience_card", inputs=args, outputs=card, call_number=calls + 1)
            return {"content": [{"type": "text", "text": json.dumps(card, ensure_ascii=False)}]}

        server = create_mcp_server(name="taskforge_stage_i_repair", version="1.0.0",
                                       tools=[code_exec, budget_status, time_remaining,
                                              *self._create_package_tools(
                                                  package_root=self.sandbox.workspace / "package",
                                                  verifier=self._package_verifier,
                                                  transcript=transcript,
                                              ),
                                              card_previews, card_search, card_get])
        options: Any = None
        client: Any = None
        try:
            time_budget_note = (
                f"{self.timeout_seconds // 60}-minute time limit"
                if self.timeout_seconds is not None else "no overall wall-clock time limit"
            )
            with GLMAccountingProxy(
                upstream, api_key, meter, request_deadline_seconds=self.timeout_seconds,
                agent_timer=timer,
                warning_after_cost_usd=self.max_cost_usd * warning_threshold_fraction(),
                warning_after_seconds=(
                    self.timeout_seconds * warning_threshold_fraction()
                    if self.timeout_seconds is not None else None
                ),
                warning_time_limit_seconds=self.timeout_seconds,
                started_at=started,
            ) as proxy:
                spec = AgentSpec(
                    role_instructions=(
                        "You are TaskForge Stage I's package repair agent. Inspect the complete package, "
                        "the read-only before snapshot, and solver evidence. First browse shared experience-card previews, "
                        "then inspect relevant cards, including cross-topic cards, through read-only MCP tools. Treat them as optional design hypotheses, not requirements; "
                        "apply a lesson only when current task evidence supports it, and justify every change from this task. "
                        "Use the package read/write/list/delete tools for structured file operations and code_exec for shell inspection, edits, and bounded checks. "
                        "Run run_preflight during construction and after changes; use verify_package when the package is coherent, then inspect its full reports under /workspace/.taskforge-verification with code_exec. "
                        "Check budget_status and time_remaining when useful. Return the required JSON "
                        f"repair summary when finished. There is no fixed tool-call limit; work within this repair run's "
                        f"${self.max_cost_usd:.2f} cost cap and {time_budget_note}. Do not use network or other tools."
                    ),
                    model=GLM_CLAUDE_CODE_MODEL,
                    working_directory=self.sandbox.workspace,
                    mcp_servers={"taskforge_stage_i_repair": server},
                    allowed_tools=("mcp__taskforge_stage_i_repair__code_exec",
                                   "mcp__taskforge_stage_i_repair__budget_status",
                                   "mcp__taskforge_stage_i_repair__time_remaining",
                                   "mcp__taskforge_stage_i_repair__write_task_file",
                                   "mcp__taskforge_stage_i_repair__write_task_files",
                                   "mcp__taskforge_stage_i_repair__read_task_file",
                                   "mcp__taskforge_stage_i_repair__list_task_files",
                                   "mcp__taskforge_stage_i_repair__run_preflight",
                                   "mcp__taskforge_stage_i_repair__verify_package",
                                   "mcp__taskforge_stage_i_repair__delete_task_file",
                                   "mcp__taskforge_stage_i_repair__list_experience_card_previews",
                                   "mcp__taskforge_stage_i_repair__search_experience_cards",
                                   "mcp__taskforge_stage_i_repair__get_experience_card"),
                    permission_mode="dontAsk", setting_sources=(), strict_mcp_config=True,
                    max_turns=None, max_budget_usd=None,
                    environment=glm_claude_code_env(proxy_url=proxy.base_url, max_output_tokens=model_token_limit("I", "reviser")),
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
                                    model=GLM_CLAUDE_CODE_MODEL, stage="I/repair",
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
                                    error = str(result_data["errors"] or "Claude Code repair agent failed")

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
            error = (
                f"Stage I repair exceeded its {self.timeout_seconds}-second wall-clock limit"
                if self.timeout_seconds is not None else "Stage I repair timed out unexpectedly"
            )
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        finally:
            sandbox_info = self.sandbox.session_info
            sandbox_stop = self.sandbox.session_stop
            self._write_transcript(transcript, meter, sandbox_stop)

        status = meter.status()
        json_repair = None
        if error is None:
            try:
                repair_result = _require_object(result_text)
            except Exception as exc:
                result_text, repair_result, json_repair = await repair_json_output(
                    stage="Stage I reviser", original_prompt=prompt, invalid_output=result_text,
                    validation_error=f"{type(exc).__name__}: {exc}",
                    validator=_require_object,
                    output_dir=self.output_dir / "json-repair-agent", progress=self.progress,
                )
        else:
            repair_result = {}
        result = {
            **repair_result,
            "agent_status": "completed" if error is None else "failed",
            "error": error,
            "model": GLM_CLAUDE_CODE_MODEL,
            "harness": "claude-agent-sdk",
            "elapsed_seconds": timer.elapsed_seconds(),
            "wall_elapsed_seconds": time.monotonic() - started,
            "time_limit_seconds": self.timeout_seconds,
            "max_cost_usd": self.max_cost_usd,
            "estimated_glm_cost_usd": status.get("estimated_spent_usd"),
            "glm_accounting": status,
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
            "transcript": str((self.output_dir / "repair-agent-transcript.json").resolve()),
            "model_outputs_transcript": str((self.output_dir / "model-outputs.jsonl").resolve()),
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


def _require_object(text: str) -> dict[str, Any]:
    value = _json_from_text(text)
    if not isinstance(value, dict):
        raise ValueError("response must be a JSON object")
    required = {
        "status", "stop_reason", "files_changed", "changes_made", "unresolved",
        "needs_fresh_solver_trials", "repair_log_path", "lineage_updated", "notes_for_next_round",
    }
    if not required <= value.keys():
        raise ValueError(f"response is missing required fields: {sorted(required - value.keys())}")
    if value.get("status") not in {"updated", "accepted", "discarded"}:
        raise ValueError("status must be updated, accepted, or discarded")
    if not isinstance(value.get("files_changed"), list) or not isinstance(value.get("unresolved"), list):
        raise ValueError("files_changed and unresolved must be arrays")
    if not isinstance(value.get("needs_fresh_solver_trials"), bool):
        raise ValueError("needs_fresh_solver_trials must be a boolean")
    return value
