"""GLM-backed Claude Code agent used for bounded Stage I package repair."""
from __future__ import annotations
from infra.validation_diagnostics import validation_error_message, wire_stop_reason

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
from infra.operator_tools import operator_guidance, sdk_operator_tools, operator_tool_definitions
from memory.experience_memory import memory_path
from memory.lesson_retrieval import get_transferable_lessons, get_random_transferable_lessons
from infra.backends import AgentSpec
from infra.backends.claude import ClaudeConversation, create_mcp_server, sdk_tool
from infra.tool_call_logging import append_tool_call_markdown, log_tool_call
from infra.benchmark_paper_reader import PAPER_AGENT_INSTRUCTION, read_benchmark_paper_section
from ..stage_h._generation_claude import _PackageTools, _package_tool_definitions
from ..stage_h._generation_common import ROLE_DIRS, _safe_relative_path, _write_json
from ..stage_h.package_verification import run_package_verification
from infra.dependency_plan import parse_dependencies, parse_environment_plan
from infra.stage_h_dependencies import DependencyRequests, apply_reviser_solver_requests
from infra.stage_h_environment import prepare_authoring_image, check_authoring_capabilities
from infra.backends.sandbox import DockerSandbox


def _json_from_text(text: str) -> Any:
    return parse_json_object_response(text, source='Stage I repair response')


class RefinementRepairAgent:
    """Run Claude Code on GLM with a repair-specific budget and optional time cap."""

    def __init__(self, output_dir: Path, sandbox: Any, *, max_cost_usd: float | None = None,
                 timeout_seconds: int | None = None,
                 experience_memory_path: str | Path | None = None, operator_category: str | None = None,
                 progress: Callable[[dict[str, Any]], None] | None = None):
        limits = agent_limits("I", "reviser")
        self.output_dir = output_dir
        self.sandbox = sandbox
        self.operator_category = operator_category
        self.max_cost_usd = float(limits["cost_limit_usd"] if max_cost_usd is None else max_cost_usd)
        configured_timeout = limits["time_limit_seconds"] if timeout_seconds is None else timeout_seconds
        self.timeout_seconds = int(configured_timeout) if configured_timeout is not None else None
        self.experience_memory_path = memory_path(experience_memory_path)
        self.progress = progress
        self._original_environment_plan = None
        self._legacy_dependencies = False

    def _sync_dependencies(self, package_root: Path) -> None:
        path = package_root / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        plan = apply_reviser_solver_requests(self._original_environment_plan, self.output_dir)
        if plan is not None:
            manifest["environment_plan"] = plan
            if self._legacy_dependencies:
                manifest["legacy_dependency_inference"] = True
            _write_json(path, manifest)

    def _package_verifier(self, package_root: Path, purposes: dict[tuple[str, str], str]) -> dict[str, Any]:
        """Run Stage H's full package verifier on a snapshot of the current revision."""
        self._sync_dependencies(package_root)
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
        manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
        self._original_environment_plan = manifest.get("environment_plan")
        self._legacy_dependencies = self._original_environment_plan is None or bool(manifest.get("legacy_dependency_inference"))
        solver_plan = (self._original_environment_plan or {}).get(
            "solver", {"dependencies": {"python": [], "os": []}}
        )
        # The reviser starts from the solver image. Its authoring scope refers
        # to this reviser session, and solver scope controls the published image.
        reviser_plan = {"authoring": solver_plan, "solver": solver_plan}
        package_tools.dependency_requests = DependencyRequests(reviser_plan, self.output_dir)
        base_sandbox = self.sandbox

        def rebuild_reviser(plan: dict) -> None:
            initial = solver_plan["dependencies"]
            additions = {
                kind: [entry for entry in plan["authoring"]["dependencies"][kind] if entry not in initial[kind]]
                for kind in ("python", "os")
            }
            deps = parse_dependencies(additions, "Stage I reviser")
            profile = {"build_image": True, "system_packages": deps["apt"],
                       "planned_python_packages": deps["pip"], "required_imports": deps["imports"],
                       "required_executables": deps["executables"], "use_repository_requirements": False}
            image = prepare_authoring_image(profile, None, base_image=base_sandbox.image_tag,
                                            image_namespace="taskforge-stage-i-reviser")
            previous = self.sandbox
            replacement = DockerSandbox(image, None, previous.workspace, previous.report_dir,
                                        previous.policy(), read_only_mounts=previous.read_only_mounts)
            try:
                replacement.start()
                check_authoring_capabilities(replacement, profile)
            except Exception:
                replacement.stop()
                raise
            self.sandbox = package_tools.sandbox = replacement
            previous.stop()

        package_tools.rebuild_authoring = rebuild_reviser
        python_types = {
            "string": str, "integer": int, "number": float,
            "boolean": bool, "array": list, "object": dict,
        }
        generated = []
        excluded = {
            "code_exec", "get_transferable_lessons", "get_random_transferable_lessons",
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

        @sdk_tool("code_exec", "Run a bounded shell command in the isolated Stage I repair workspace.", {"type": "object", "properties": {"cmd": {"type": "string"},
                  "persistent_background": {"type": "boolean"}}, "required": ["cmd"]})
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
                result = self.sandbox.execute(command, command_timeout, persistent_background=True) if args.get("persistent_background") is True else self.sandbox.execute(command, command_timeout)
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

        @sdk_tool(
            "read_benchmark_paper_section",
            "Read the complete text of a named section from the local benchmark-design paper. Use a document and section ID from the prompt's index.",
            {"doc_id": str, "section_id": str},
        )
        async def read_paper_pages(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            value = read_benchmark_paper_section(args.get("doc_id"), args.get("section_id"))
            transcript.append({"type": "tool_result", "name": "read_benchmark_paper_section",
                               "input": args, "page_range": value["page_range"],
                               "section_id": value["section_id"]})
            if self.progress:
                log_tool_call(self.progress, "I/reviser", "benchmark_paper", "read_benchmark_paper_section")
            append_tool_call_markdown(self.output_dir / "tool_calls.md", server="benchmark_paper",
                                      tool="read_benchmark_paper_section", inputs=args, outputs=value,
                                      call_number=calls)
            return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}

        @sdk_tool("get_transferable_lessons", "Retrieve individual lessons matching your current problem by semantic similarity. Count must be 1–20.", {"query": str, "count": int})
        async def semantic_lessons(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            lessons = get_transferable_lessons(args["query"], args.get("count", 5), path=self.experience_memory_path)
            transcript.append({"type": "tool_result", "name": "get_transferable_lessons", "input": args, "result_count": len(lessons)})
            append_tool_call_markdown(self.output_dir / "tool_calls.md", server="experience_memory",
                                      tool="get_transferable_lessons", inputs=args, outputs=lessons, call_number=calls)
            return {"content": [{"type": "text", "text": json.dumps({"lessons": lessons}, ensure_ascii=False)}]}

        @sdk_tool("get_random_transferable_lessons", "Sample individual lessons uniformly across memory. Count must be 1–20.", {"count": int})
        async def random_lessons(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            lessons = get_random_transferable_lessons(args.get("count", 5), path=self.experience_memory_path)
            transcript.append({"type": "tool_result", "name": "get_random_transferable_lessons", "input": args, "result_count": len(lessons)})
            append_tool_call_markdown(self.output_dir / "tool_calls.md", server="experience_memory",
                                      tool="get_random_transferable_lessons", inputs=args, outputs=lessons, call_number=calls)
            return {"content": [{"type": "text", "text": json.dumps({"lessons": lessons}, ensure_ascii=False)}]}

        def record_operator(name, args, output):
            nonlocal calls
            calls += 1
            transcript.append({"type": "tool_result", "name": name, "input": args, "result": output})
            append_tool_call_markdown(self.output_dir / "tool_calls.md", server="local_operators",
                                      tool=name, inputs=args, outputs=output, call_number=calls)

        operator_tools = sdk_operator_tools(self.operator_category, record_operator)
        server = create_mcp_server(name="taskforge_stage_i_repair", version="1.0.0",
                                       tools=[code_exec, budget_status, time_remaining, read_paper_pages,
                                              *self._create_package_tools(
                                                  package_root=self.sandbox.workspace / "package",
                                                  verifier=self._package_verifier,
                                                  transcript=transcript,
                                              ),
                                              semantic_lessons, random_lessons, *operator_tools])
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
                trace_path=self.output_dir / "model-wire-trace.jsonl",
            ) as proxy:
                spec = AgentSpec(
                    role_instructions=(
                        "You are TaskForge Stage I's package repair agent. Inspect the complete package, "
                        "the read-only before snapshot, and solver evidence. Use get_transferable_lessons(query, count) for relevant lessons or get_random_transferable_lessons(count) for exploration, up to 20 per call. Treat them as optional design hypotheses, not requirements; "
                        "apply a lesson only when current task evidence supports it, and justify every change from this task. "
                        f"{PAPER_AGENT_INSTRUCTION} "
                        "Use the package read/write/list/delete tools for structured file operations and code_exec for shell inspection, edits, and bounded checks. "
                        "Use inspect_dependencies and install_dependency to recover from missing packages. "
                        "Run run_preflight during construction and after changes; use verify_package when the package is coherent, then inspect its full reports under /workspace/.taskforge-verification with code_exec. "
                        "Check budget_status and time_remaining when useful. Return the required JSON "
                        f"repair summary when finished. There is no fixed tool-call limit; work within this repair run's "
                        f"${self.max_cost_usd:.2f} cost cap and {time_budget_note}. Do not use network or other tools."
                    ) + operator_guidance(self.operator_category, "I_reviser"),
                    model=GLM_CLAUDE_CODE_MODEL,
                    working_directory=self.sandbox.workspace,
                    mcp_servers={"taskforge_stage_i_repair": server},
                    allowed_tools=("mcp__taskforge_stage_i_repair__code_exec",
                                   "mcp__taskforge_stage_i_repair__budget_status",
                                   "mcp__taskforge_stage_i_repair__time_remaining",
                                   "mcp__taskforge_stage_i_repair__read_benchmark_paper_section",
                                   "mcp__taskforge_stage_i_repair__write_task_file",
                                   "mcp__taskforge_stage_i_repair__write_task_files",
                                   "mcp__taskforge_stage_i_repair__read_task_file",
                                   "mcp__taskforge_stage_i_repair__list_task_files",
                                   "mcp__taskforge_stage_i_repair__run_preflight",
                                   "mcp__taskforge_stage_i_repair__verify_package",
                                   "mcp__taskforge_stage_i_repair__delete_task_file",
                                   "mcp__taskforge_stage_i_repair__inspect_dependencies",
                                   "mcp__taskforge_stage_i_repair__install_dependency",
                                   "mcp__taskforge_stage_i_repair__get_random_transferable_lessons",
                                   "mcp__taskforge_stage_i_repair__get_transferable_lessons",
                                   *(f"mcp__taskforge_stage_i_repair__{d['name']}" for d in operator_tool_definitions(self.operator_category)),
                                   ),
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
                                    response={"content": list(message.blocks), "usage": usage or {},
                                              "stop_reason": message.data.get("stop_reason")},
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
            self.sandbox.stop()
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
                    stage="Stage I reviser", origin_result={**(result_data or {}), "glm_accounting": meter.status(), "elapsed_seconds": timer.elapsed_seconds(), "time_limit_seconds": self.timeout_seconds},
                    origin_working_directory=self.sandbox.workspace, original_prompt=prompt, invalid_output=result_text,
                    validation_error=validation_error_message(exc, {"response_stop_reason": wire_stop_reason(self.output_dir / "model-wire-trace.jsonl", result_text)}),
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
            "model_wire_trace": str((self.output_dir / "model-wire-trace.jsonl").resolve()),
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
    from infra.json_validation import validate_response_schema
    from stages.response_schemas import I_REPAIR
    validate_response_schema(value, I_REPAIR)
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
