"""GLM-backed Claude Code agent for Stage I task validity and difficulty review."""
from __future__ import annotations
from infra.validation_diagnostics import validation_error_message, wire_stop_reason

from stages.stage_i.objective_assessment import validate_objective_assessments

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
from infra.benchmark_paper_reader import PAPER_AGENT_INSTRUCTION, read_benchmark_paper_section
from infra.operator_tools import operator_guidance, sdk_operator_tools, operator_tool_definitions
from infra.calibration import JudgeReport


def _json_from_text(text: str) -> Any:
    return parse_json_object_response(text, source='Stage I judge response')


class RefinementJudgeAgent:
    """Run the Stage I judge in an isolated, writable copy of the task evidence."""

    def __init__(self, output_dir: Path, sandbox: Any, *, max_cost_usd: float | None = None,
                 timeout_seconds: int | None = None, operator_category: str | None = None,
                 progress: Callable[[dict[str, Any]], None] | None = None):
        limits = agent_limits("I", "judge")
        self.output_dir = output_dir
        self.sandbox = sandbox
        self.operator_category = operator_category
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
                log_tool_call(self.progress, "I/judge", "benchmark_paper", "read_benchmark_paper_section")
            append_tool_call_markdown(self.output_dir / "tool_calls.md", server="benchmark_paper",
                                      tool="read_benchmark_paper_section", inputs=args, outputs=value,
                                      call_number=calls)
            return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}

        def record_operator(name, args, output):
            nonlocal calls
            calls += 1
            transcript.append({"type": "tool_result", "name": name, "input": args, "result": output})
            append_tool_call_markdown(self.output_dir / "tool_calls.md", server="local_operators",
                                      tool=name, inputs=args, outputs=output, call_number=calls)

        operator_tools = sdk_operator_tools(self.operator_category, record_operator)
        server = create_mcp_server(name="taskforge_stage_i_judge", version="1.0.0",
                                       tools=[code_exec, read_paper_pages, budget_status, *operator_tools])
        result_data = {}
        try:
            with GLMAccountingProxy(
                upstream, api_key, meter, request_deadline_seconds=self.timeout_seconds,
                agent_timer=timer,
                warning_after_cost_usd=self.max_cost_usd * warning_threshold_fraction(),
                warning_after_seconds=self.timeout_seconds * warning_threshold_fraction(),
                warning_time_limit_seconds=self.timeout_seconds,
                started_at=started,
                trace_path=self.output_dir / "model-wire-trace.jsonl",
            ) as proxy:
                time_budget_minutes = self.timeout_seconds // 60
                spec = AgentSpec(
                    role_instructions=(
                        "You are TaskForge Stage I's benchmark judge. Inspect the task package and all solver "
                        "trial evidence using code_exec. You may create experiments in this disposable judge "
                        "workspace. Do not use network. "
                        f"{PAPER_AGENT_INSTRUCTION} "
                        f"There is no fixed tool-call limit; work within this judge run's cost and {time_budget_minutes}-minute time limits. "
                        "Return only the required JSON judgment when finished."
                    ) + operator_guidance(self.operator_category, "I_judge"),
                    model=GLM_CLAUDE_CODE_MODEL,
                    working_directory=self.sandbox.workspace,
                    mcp_servers={"taskforge_stage_i_judge": server},
                    allowed_tools=("mcp__taskforge_stage_i_judge__code_exec",
                                   "mcp__taskforge_stage_i_judge__read_benchmark_paper_section",
                                   "mcp__taskforge_stage_i_judge__budget_status",
                                   *(f"mcp__taskforge_stage_i_judge__{d['name']}" for d in operator_tool_definitions(self.operator_category))),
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
            result_text, judgment, json_repair = await _parse_or_repair_judgment(
                prompt, result_text, self.output_dir / "json-repair-agent", self.progress,
                response_stop_reason=wire_stop_reason(self.output_dir / "model-wire-trace.jsonl", result_text),
                origin_result={**(result_data or {}), "glm_accounting": meter.status(), "elapsed_seconds": timer.elapsed_seconds(), "time_limit_seconds": self.timeout_seconds},
                origin_working_directory=self.sandbox.workspace,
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
            "model_wire_trace": str((self.output_dir / "model-wire-trace.jsonl").resolve()),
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
    from infra.json_validation import validate_response_schema, validate_checks, require_equal
    from stages.response_schemas import I_RESPONSE
    validate_response_schema(value, I_RESPONSE)
    findings = value["verifiability_findings"]

    def check_new_idea():
        if value["next_action"] == "new_idea" and not value["new_idea_brief"].strip():
            raise ValueError("must be non-empty when next_action is new_idea")

    def check_ids():
        ids = [item["finding_id"] for item in findings]
        if len(ids) != len(set(ids)):
            raise ValueError("finding IDs must be unique")

    validate_checks([
        ("$.verifiable", lambda: require_equal(value["verifiable"], not value["grading_issues"] and not value["task_issues"],
                                               "must agree with grading_issues and task_issues")),
        ("$.grading_issues", lambda: require_equal(value["grading_issues"], any(f["category"] in {"Rubric", "Grader"} for f in findings),
                                                 "must agree with findings")),
        ("$.task_issues", lambda: require_equal(value["task_issues"], any(f["category"] in {"Task", "Workspace"} for f in findings),
                                              "must agree with findings")),
        ("$.objective_assessments", lambda: validate_objective_assessments(value["objective_assessments"])),
        ("$.calibration_report", lambda: JudgeReport.from_dict(value["calibration_report"])),
        ("$.verifiability_findings", check_ids),
        ("$.new_idea_brief", check_new_idea),
    ])
    if not isinstance(value, dict):
        raise ValueError("response must be a JSON object")
    required = {
        "verifiable", "grading_issues", "task_issues", "summary",
        "verifiability_findings", "difficulty_findings", "revision_brief", "calibration_report",
        "next_action", "new_idea_brief", "objective_assessments", "difficulty_findings_summary",
    }
    if set(value) != required:
        raise ValueError(f"response must contain exactly these fields: {sorted(required)}")
    if any(not isinstance(value.get(key), bool) for key in ("verifiable", "grading_issues", "task_issues")):
        raise ValueError("verifiability fields must be booleans")
    if value["verifiable"] != (not value["grading_issues"] and not value["task_issues"]):
        raise ValueError("verifiable must agree with grading_issues and task_issues")
    if not isinstance(value.get("difficulty_findings_summary"), str) or not value["difficulty_findings_summary"].strip():
        raise ValueError("difficulty_findings_summary must be a non-empty string")
    validate_objective_assessments(value.get("objective_assessments"))
    JudgeReport.from_dict(value.get("calibration_report"))
    if not isinstance(value.get("summary"), str) or not isinstance(value.get("revision_brief"), str):
        raise ValueError("summary and revision_brief must be strings")
    if not value["summary"].strip():
        raise ValueError("summary must be a non-empty string")
    if value["next_action"] not in {"revise_current", "new_idea"}:
        raise ValueError("next_action must be 'revise_current' or 'new_idea'")
    if not isinstance(value["new_idea_brief"], str):
        raise ValueError("new_idea_brief must be a string")
    if value["next_action"] == "new_idea" and not value["new_idea_brief"].strip():
        raise ValueError("new_idea_brief must be non-empty when next_action is 'new_idea'")
    if not isinstance(value.get("verifiability_findings"), list) or not isinstance(value.get("difficulty_findings"), list):
        raise ValueError("finding fields must be arrays")
    if not value["difficulty_findings"]:
        raise ValueError("at least one evidence-based difficulty finding is required")
    findings = value["verifiability_findings"]
    seen_finding_ids: set[str] = set()
    issue_categories = {"Task", "Rubric", "Workspace", "Grader"}
    for index, finding in enumerate(findings):
        required_finding_fields = {"finding_id", "category", "rubric_item_index", "summary", "evidence"}
        if not isinstance(finding, dict) or set(finding) != required_finding_fields:
            raise ValueError(f"verifiability finding {index} must contain exactly {sorted(required_finding_fields)}")
        finding_id = finding["finding_id"]
        if not isinstance(finding_id, str) or not finding_id.strip() or finding_id in seen_finding_ids:
            raise ValueError(f"verifiability finding {index} needs a unique non-empty finding_id")
        seen_finding_ids.add(finding_id)
        if finding["category"] not in issue_categories:
            raise ValueError(f"verifiability finding {index} has an invalid category")
        rubric_index = finding["rubric_item_index"]
        if rubric_index is not None and (not isinstance(rubric_index, int) or isinstance(rubric_index, bool) or rubric_index < 0):
            raise ValueError(f"verifiability finding {index} rubric_item_index must be null or a non-negative integer")
        if not isinstance(finding["summary"], str) or not finding["summary"].strip():
            raise ValueError(f"verifiability finding {index} needs a non-empty summary")
        _validate_judge_evidence(finding["evidence"], f"verifiability finding {index}")
    if value["grading_issues"] != any(item["category"] in {"Rubric", "Grader"} for item in findings):
        raise ValueError("grading_issues must agree with Rubric/Grader verifiability findings")
    if value["task_issues"] != any(item["category"] in {"Task", "Workspace"} for item in findings):
        raise ValueError("task_issues must agree with Task/Workspace verifiability findings")
    for index, finding in enumerate(value["difficulty_findings"]):
        if not isinstance(finding, dict) or not isinstance(finding.get("summary"), str) or not finding["summary"].strip():
            raise ValueError(f"difficulty finding {index} needs a non-empty summary")
        _validate_judge_evidence(finding.get("evidence"), f"difficulty finding {index}")
    return value


async def _parse_or_repair_judgment(
    prompt: str, response: str, output_dir: Path,
    progress: Callable[[dict[str, Any]], None] | None = None,
    response_stop_reason: str | None = None,
    origin_result=None, origin_working_directory=None, origin_confinement=None,
) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
    """Validate syntax and the complete response schema, repairing either once if needed."""
    try:
        return response, _require_object(response), None
    except Exception as exc:
        return await repair_json_output(
            stage="Stage I judge", origin_result=origin_result, origin_working_directory=origin_working_directory,
            origin_confinement=origin_confinement, original_prompt=prompt, invalid_output=response,
            validation_error=validation_error_message(exc, {"response_stop_reason": response_stop_reason}),
            validator=_require_object, output_dir=output_dir, progress=progress,
        )


def _validate_judge_evidence(value: Any, owner: str) -> None:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{owner} evidence must be a non-empty array")
    for index, evidence in enumerate(value):
        if not isinstance(evidence, dict) or any(
            not isinstance(evidence.get(field), str) or not evidence[field].strip()
            for field in ("source", "reference", "quote_or_value")
        ):
            raise ValueError(f"{owner} evidence item {index} needs non-empty source, reference, and quote_or_value strings")
