"""Stage I: generate an initial task package from a Stage G-cleared specification."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from .stage_b import MODEL_ID
from .stage_f import _parse_json, _validate_spec
from .package_contract import validate_package_layout, validate_stage_j_manifest

PROMPT_PATH = Path(__file__).resolve().parents[1] / "prompts" / "task_implementer.md"
ROLES = {"solver_visible", "solutions", "grader", "authoring"}
ROLE_DIRS = {
    "solver_visible": "workspace",
    "solutions": "solutions",
    "grader": "grader",
    "authoring": "authoring",
}
MAX_FILE_BYTES = 2_000_000
MAX_PACKAGE_BYTES = 15_000_000
AGENT_MAX_TURNS = 20
AGENT_MAX_BUDGET_USD = 1.75
GLM_DEFAULT_SOFT_TARGET_USD = 1.75
GLM_DEFAULT_HARD_LIMIT_USD = 1.75
GLM_DEFAULT_VALIDATION_REPAIR_LIMIT_USD = 0.01
GLM_GENERATION_ATTEMPTS = 3


class _StageIGenerationError(RuntimeError):
    """A failed Stage I generation request that may be retried safely."""


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _safe_relative_path(value: Any) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\x00" in value or "\\" in value:
        raise ValueError(f"unsafe Stage I file path: {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError(f"Stage I file path must be a clean relative path: {value!r}")
    return path


def _validate_approval(spec_path: Path, approval_status_path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    status = json.loads(approval_status_path.read_text(encoding="utf-8"))
    allowed_statuses = {"spec_approved_by_reviser_loop", "spec_proceeding_after_review_limit"}
    if not isinstance(status, dict) or status.get("status") not in allowed_statuses:
        raise ValueError(
            "Stage I requires a Stage G status of 'spec_approved_by_reviser_loop' "
            "or 'spec_proceeding_after_review_limit'"
        )
    recorded_spec = status.get("task_spec")
    if not isinstance(recorded_spec, str) or not recorded_spec.strip():
        raise ValueError("Stage G status does not identify its task_spec")
    recorded_path = Path(recorded_spec)
    if not recorded_path.is_absolute():
        recorded_path = Path.cwd() / recorded_path
    if recorded_path.resolve() != spec_path.resolve():
        raise ValueError("the supplied spec path does not match the task_spec recorded in Stage G status")
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    if not isinstance(spec, dict):
        raise ValueError("approved task spec must contain a JSON object")
    # Stage I does not have the accepted idea at hand, so it checks the spec's own structure
    # with its category/objective fields mirrored as the protected idea values.
    protected_idea = {key: spec.get(key) for key in ("category", "subcategory", "objective", "core_challenge", "expected_deliverable")}
    _validate_spec(spec, protected_idea)
    return spec, status


def _render_prompt(spec: dict[str, Any]) -> str:
    template = PROMPT_PATH.read_text(encoding="utf-8")
    return template.replace("{{STAGE_G_SPEC_JSON}}", json.dumps(spec, indent=2, ensure_ascii=False))


def _load_stage_g_review_context(status: dict[str, Any]) -> dict[str, Any]:
    review_path = status.get("stage_g_review")
    if not isinstance(review_path, str) or not review_path.strip():
        return {"stage_g_status": status.get("status"), "review_rounds": []}
    path = Path(review_path)
    if not path.is_absolute():
        path = Path.cwd() / path
    summary = json.loads(path.read_text(encoding="utf-8"))
    rounds = summary.get("rounds", []) if isinstance(summary, dict) else []
    review_rounds = []
    for item in rounds:
        if not isinstance(item, dict):
            continue
        review_rounds.append({
            key: item[key]
            for key in ("reviewer", "decision", "findings", "changes")
            if key in item
        })
    return {
        "stage_g_status": status.get("status"),
        "review_summary_status": summary.get("status") if isinstance(summary, dict) else None,
        "reviewers_used": summary.get("reviewers_used") if isinstance(summary, dict) else None,
        "review_rounds": review_rounds,
    }


def _implementation_validation(value: dict[str, Any]) -> tuple[list[dict[str, str]], list[str]]:
    """Collect all detectable package-contract errors in one pass."""
    errors: list[str] = []
    expected = {"decision", "summary", "blocking_questions", "implementation_notes", "files"}
    if not isinstance(value, dict):
        return [], ["Stage I response must be a JSON object"]
    if set(value) != expected:
        errors.append(f"Stage I response must contain exactly: {sorted(expected)}")
    decision = value.get("decision")
    if not isinstance(decision, str) or decision not in {"ready", "blocked"}:
        errors.append("Stage I decision must be 'ready' or 'blocked'")
    if not isinstance(value.get("summary"), str) or not value["summary"].strip():
        errors.append("Stage I summary must be a non-empty string")
    for field in ("blocking_questions", "implementation_notes"):
        items = value.get(field)
        if not isinstance(items, list):
            errors.append(f"Stage I {field} must be an array")
        elif any(not isinstance(item, str) or not item.strip() for item in items):
            errors.append(f"Stage I {field} must contain only non-empty strings")

    raw_files = value.get("files")
    if not isinstance(raw_files, list):
        errors.append("Stage I files must be an array")
        raw_files = []
    files: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    roles_present: set[str] = set()
    total_bytes = 0
    for index, item in enumerate(raw_files):
        if not isinstance(item, dict) or set(item) != {"role", "path", "purpose", "content"}:
            errors.append(f"file entry {index} must contain exactly role, path, purpose, and content")
            continue
        role = item.get("role")
        if role not in ROLES:
            errors.append(f"file entry {index} has invalid role {role!r}")
            continue
        try:
            relative = _safe_relative_path(item.get("path"))
        except (TypeError, ValueError) as exc:
            errors.append(f"file entry {index} has invalid path: {exc}")
            continue
        folded = (role, relative.as_posix().casefold())
        if folded in seen:
            errors.append(f"duplicate Stage I output path: {role}/{relative}")
            continue
        seen.add(folded)
        purpose, content = item.get("purpose"), item.get("content")
        if not isinstance(purpose, str) or not purpose.strip():
            errors.append(f"{role}/{relative} purpose must be non-empty text")
        if not isinstance(content, str) or not content.strip():
            errors.append(f"{role}/{relative} content must be non-empty text")
            continue
        size = len(content.encode("utf-8"))
        if size > MAX_FILE_BYTES:
            errors.append(f"Stage I file exceeds {MAX_FILE_BYTES} bytes: {role}/{relative}")
        total_bytes += size
        roles_present.add(role)
        files.append({"role": role, "path": relative.as_posix(),
                      "purpose": purpose if isinstance(purpose, str) else "", "content": content})
    if total_bytes > MAX_PACKAGE_BYTES:
        errors.append(f"Stage I package exceeds maximum total size of {MAX_PACKAGE_BYTES} bytes")

    if decision == "blocked":
        questions = value.get("blocking_questions")
        if not isinstance(questions, list) or not questions or files:
            errors.append("a blocked Stage I result needs questions and must not contain files")
    elif decision == "ready":
        questions = value.get("blocking_questions")
        if isinstance(questions, list) and questions:
            errors.append("a ready Stage I result cannot have blocking questions")
        missing_roles = ROLES - roles_present
        if missing_roles:
            errors.append(f"ready Stage I result is missing file roles: {sorted(missing_roles)}")

        manifests = [x for x in files if x["role"] == "authoring" and x["path"] == "verification.json"]
        if len(manifests) != 1:
            errors.append("ready Stage I result must include exactly one authoring/verification.json manifest")
        else:
            try:
                data = json.loads(manifests[0]["content"])
            except json.JSONDecodeError:
                errors.append("authoring/verification.json must contain valid JSON")
            else:
                authoring_files = {
                    item["path"][len("image/"):]: item["content"]
                    for item in files
                    if item["role"] == "authoring" and item["path"].startswith("image/")
                }
                role_files: dict[str, set[str]] = {}
                for item in files:
                    role_files.setdefault(item["role"], set()).add(item["path"])
                _, manifest_errors = validate_stage_j_manifest(
                    data, authoring_files, role_files=role_files,
                )
                errors.extend(manifest_errors)
        if not any(x["role"] == "authoring" and x["path"] == "image/requirements.in" for x in files):
            errors.append("ready Stage I result must include authoring/image/requirements.in")

        rubrics = [x for x in files if x["role"] == "authoring" and x["path"] == "rubric.json"]
        if len(rubrics) != 1:
            errors.append("ready Stage I result must include exactly one authoring/rubric.json")
        else:
            try:
                rubric = json.loads(rubrics[0]["content"])
            except json.JSONDecodeError:
                errors.append("authoring/rubric.json must contain valid JSON")
            else:
                if not isinstance(rubric, list) or not rubric:
                    errors.append("authoring/rubric.json must be a non-empty ordered list")
                else:
                    for index, item in enumerate(rubric):
                        if not isinstance(item, dict) or set(item) != {"score", "criterion", "required", "tags"}:
                            errors.append(f"rubric item {index} needs exactly score, criterion, required, and tags")
                            continue
                        if not isinstance(item["score"], int) or isinstance(item["score"], bool) or item["score"] == 0:
                            errors.append(f"rubric item {index} score must be a non-zero integer")
                        if not isinstance(item["criterion"], str) or not item["criterion"].strip():
                            errors.append(f"rubric item {index} criterion must be non-empty text")
                        if not isinstance(item["required"], bool):
                            errors.append(f"rubric item {index} required must be boolean")
                        if not isinstance(item["tags"], list) or any(not isinstance(tag, str) or not tag.strip() for tag in item["tags"]):
                            errors.append(f"rubric item {index} tags must be an array of non-empty strings")

        synthetic = [x for x in files if x["role"] == "solver_visible" and x["path"] == "synthetic/manifest.json"]
        if len(synthetic) != 1:
            errors.append("ready Stage I result must include exactly one workspace/synthetic/manifest.json")
        else:
            try:
                manifest = json.loads(synthetic[0]["content"])
            except json.JSONDecodeError:
                errors.append("workspace/synthetic/manifest.json must contain valid JSON")
            else:
                if not isinstance(manifest, dict) or set(manifest) != {"version", "files"} or manifest.get("version") != 1 or not isinstance(manifest.get("files"), list):
                    errors.append("workspace/synthetic/manifest.json must have version 1 and a files array")
                else:
                    listed: dict[str, str] = {}
                    for index, entry in enumerate(manifest["files"]):
                        if not isinstance(entry, dict) or set(entry) != {"path", "sha256"}:
                            errors.append(f"synthetic manifest files[{index}] must contain exactly path and sha256")
                            continue
                        try:
                            rel = _safe_relative_path(entry.get("path")).as_posix()
                        except (TypeError, ValueError):
                            errors.append(f"synthetic manifest files[{index}] has an invalid path")
                            continue
                        digest = entry.get("sha256")
                        if rel == "manifest.json" or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                            errors.append(f"synthetic manifest files[{index}] has an invalid path or SHA-256")
                        elif rel in listed:
                            errors.append(f"synthetic manifest repeats attachment path {rel!r}")
                        else:
                            listed[rel] = digest
                    actual = {
                        x["path"][len("synthetic/"):]: hashlib.sha256(x["content"].encode("utf-8")).hexdigest()
                        for x in files if x["role"] == "solver_visible"
                        and x["path"].startswith("synthetic/") and x["path"] != "synthetic/manifest.json"
                    }
                    if listed != actual:
                        errors.append("synthetic manifest paths/hashes must exactly match the supplied synthetic attachments")
    return files, errors


def _collect_package_files(
    package_root: Path,
    purposes: dict[tuple[str, str], str],
) -> list[dict[str, str]]:
    files: list[dict[str, str]] = []
    total_bytes = 0
    for role, role_dir in ROLE_DIRS.items():
        root = package_root / role_dir
        if not root.exists():
            continue
        for path in sorted(item for item in root.rglob("*") if item.is_file()):
            if path.is_symlink():
                continue
            relative = path.relative_to(root).as_posix()
            content = path.read_text(encoding="utf-8")
            size = len(content.encode("utf-8"))
            if size > MAX_FILE_BYTES:
                raise ValueError(f"Stage I file exceeds {MAX_FILE_BYTES} bytes: {role}/{relative}")
            total_bytes += size
            if total_bytes > MAX_PACKAGE_BYTES:
                raise ValueError(f"Stage I package exceeds {MAX_PACKAGE_BYTES} bytes")
            files.append({
                "role": role,
                "path": relative,
                "purpose": purposes.get((role, relative), "Generated task-package file."),
                "content": content,
            })
    return files


def _package_preflight(
    package_root: Path,
    purposes: dict[tuple[str, str], str],
    response: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run all deterministic Stage I package checks and report every finding."""
    candidate = response or {
        "decision": "ready",
        "summary": "In-progress Stage I package preflight.",
        "blocking_questions": [],
        "implementation_notes": [],
    }
    if candidate.get("decision") != "blocked":
        _write_synthetic_manifest(package_root, purposes)
    files = _collect_package_files(package_root, purposes)
    _, errors = _implementation_validation({**candidate, "files": files})
    if candidate.get("decision") != "blocked":
        errors.extend(validate_package_layout(package_root, ROLE_DIRS))
    errors = list(dict.fromkeys(errors))
    return {
        "passed": not errors,
        "error_count": len(errors),
        "errors": errors,
        "file_count": len(files),
    }


def _verify_generated_handoff(output_dir: Path, task_id: str, files: list[dict[str, str]]) -> list[str]:
    """Check TaskForge-generated manifests/status; these are never model repair targets."""
    package_root = output_dir / "task-package"
    errors: list[str] = []
    try:
        package_manifest = json.loads((package_root / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        package_manifest = None
        errors.append(f"TaskForge could not read its generated task-package/manifest.json: {exc}")
    try:
        status = json.loads((output_dir / "status.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        status = None
        errors.append(f"TaskForge could not read its generated status.json: {exc}")

    if not isinstance(package_manifest, dict):
        errors.append("TaskForge package manifest must be a JSON object")
    else:
        if package_manifest.get("task_id") != task_id:
            errors.append("TaskForge package manifest task_id does not match the approved spec")
        if package_manifest.get("implementation_status") != "generated_unverified":
            errors.append("TaskForge package manifest has an invalid implementation_status")
        entries = package_manifest.get("files")
        if not isinstance(entries, list):
            errors.append("TaskForge package manifest files must be an array")
        else:
            expected = [
                {
                    "role": item["role"],
                    "path": (Path(ROLE_DIRS[item["role"]]) / item["path"]).as_posix(),
                    "purpose": item["purpose"],
                    "sha256": hashlib.sha256(item["content"].encode("utf-8")).hexdigest(),
                }
                for item in files
            ]
            if entries != expected:
                errors.append("TaskForge package manifest file entries do not match the generated package files")

    if not isinstance(status, dict):
        errors.append("TaskForge status must be a JSON object")
    else:
        if status.get("status") != "implementation_generated_unverified":
            errors.append("TaskForge status is not implementation_generated_unverified")
        if status.get("task_package") != str(package_root):
            errors.append("TaskForge status task_package does not point to this package")
    return errors


def _write_synthetic_manifest(package_root: Path, purposes: dict[tuple[str, str], str]) -> None:
    synthetic_root = package_root / ROLE_DIRS["solver_visible"] / "synthetic"
    synthetic_root.mkdir(parents=True, exist_ok=True)
    entries = []
    for path in sorted(item for item in synthetic_root.rglob("*") if item.is_file() and item.name != "manifest.json"):
        entries.append({
            "path": path.relative_to(synthetic_root).as_posix(),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        })
    _write_json(synthetic_root / "manifest.json", {"version": 1, "files": entries})
    purposes[("solver_visible", "synthetic/manifest.json")] = (
        "Hash manifest for all solver-visible synthetic attachments."
    )


async def _run_agent_impl(
    prompt: str,
    package_root: Path,
    purposes: dict[tuple[str, str], str],
    on_progress: Any,
    *,
    glm_mode: bool = False,
    sandbox: Any = None,
    transcript_path: Path | None = None,
    budget_usd: float = AGENT_MAX_BUDGET_USD,
    repair_budget_usd: float = GLM_DEFAULT_VALIDATION_REPAIR_LIMIT_USD,
    max_turns: int | None = AGENT_MAX_TURNS,
    accounting_proxy: Any = None,
    generation_attempt: int = 1,
    request_number_start: int = 0,
    attempt_state: dict[str, Any] | None = None,
    verifier: Any = None,
) -> tuple[str, list[dict[str, Any]], list[str]]:
    try:
        from claude_agent_sdk import (
            AssistantMessage,
            ClaudeAgentOptions,
            ClaudeSDKClient,
            ResultMessage,
            TextBlock,
            ToolUseBlock,
            create_sdk_mcp_server,
            tool,
        )
    except ImportError as exc:
        raise RuntimeError("Stage I requires `pip install -e '.[stage-i]'` for the Claude Agent SDK") from exc
    from .provider_config import GLM_CLAUDE_CODE_MODEL, glm_claude_code_env

    def budget_status() -> dict[str, Any]:
        if not glm_mode:
            return {"budget_usd": budget_usd, "tracking": "SDK budget only; live GLM estimate unavailable"}
        return accounting_proxy.meter.status()

    def add_budget_to_tool_result(result: dict[str, Any]) -> dict[str, Any]:
        if glm_mode:
            result.setdefault("content", []).append({
                "type": "text", "text": "Current budget status: " + json.dumps(budget_status())
            })
        return result

    def package_path(role_value: Any, relative_value: Any) -> tuple[str, str, Path]:
        if role_value not in ROLE_DIRS:
            raise ValueError(f"invalid Stage I file role: {role_value!r}")
        relative = _safe_relative_path(relative_value)
        role = str(role_value)
        relative_text = relative.as_posix()
        target = package_root / ROLE_DIRS[role]
        for part in relative.parts:
            target = target / part
        if package_root.resolve() not in target.resolve().parents:
            raise ValueError("Stage I tool path escapes the task package")
        return role, relative_text, target

    @tool("write_task_file", "Create or replace one UTF-8 file in a task-package role.", {
        "role": str, "path": str, "purpose": str, "content": str,
    })
    async def write_task_file(args: dict[str, Any]) -> dict[str, Any]:
        role, relative, target = package_path(args.get("role"), args.get("path"))
        purpose = args.get("purpose")
        content = args.get("content")
        if not isinstance(purpose, str) or not purpose.strip():
            raise ValueError("purpose must be non-empty text")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content must be non-empty text")
        encoded = content.encode("utf-8")
        if len(encoded) > MAX_FILE_BYTES:
            raise ValueError(f"file exceeds {MAX_FILE_BYTES} bytes")
        current_total = sum(
            item.stat().st_size for item in package_root.rglob("*")
            if item.is_file() and item != target
        ) if package_root.exists() else 0
        if current_total + len(encoded) > MAX_PACKAGE_BYTES:
            raise ValueError(f"package exceeds {MAX_PACKAGE_BYTES} bytes")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        purposes[(role, relative)] = purpose.strip()
        on_progress(f"wrote {role}/{relative}")
        result = {"content": [{"type": "text", "text": f"Wrote {role}/{relative} ({len(encoded)} bytes)."}]}
        result = add_budget_to_tool_result(result)
        turn_tool_results.append({"name": "write_task_file", "input": args, "result": result})
        return result

    @tool("read_task_file", "Read one UTF-8 file from a task-package role.", {
        "role": str, "path": str,
    })
    async def read_task_file(args: dict[str, Any]) -> dict[str, Any]:
        role, relative, target = package_path(args.get("role"), args.get("path"))
        if not target.is_file():
            raise ValueError(f"file does not exist: {role}/{relative}")
        result = {"content": [{"type": "text", "text": target.read_text(encoding="utf-8")}]}
        result = add_budget_to_tool_result(result)
        turn_tool_results.append({"name": "read_task_file", "input": args, "result": result})
        return result

    @tool("list_task_files", "List files already created in the task package.", {})
    async def list_task_files(_: dict[str, Any]) -> dict[str, Any]:
        files = _collect_package_files(package_root, purposes)
        summary = [{"role": item["role"], "path": item["path"], "purpose": item["purpose"]} for item in files]
        result = {"content": [{"type": "text", "text": json.dumps(summary, ensure_ascii=False)}]}
        result = add_budget_to_tool_result(result)
        turn_tool_results.append({"name": "list_task_files", "input": {}, "result": result})
        return result

    @tool("run_preflight", "Run all deterministic Stage I package and verification-manifest checks now and return every current finding. Safe during generation or repair.", {})
    async def run_preflight(_: dict[str, Any]) -> dict[str, Any]:
        result = _package_preflight(package_root, purposes)
        on_progress(
            f"package preflight: {'passed' if result['passed'] else str(result['error_count']) + ' finding(s)'}"
        )
        tool_result = {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}
        tool_result = add_budget_to_tool_result(tool_result)
        turn_tool_results.append({"name": "run_preflight", "input": {}, "result": result})
        return tool_result

    @tool("verify_package", "Build the current runtime and run reference, grader, alternate, negative-case, and deterministic-replay checks in isolated containers. Use this shared Stage I verifier to inspect concrete runtime failures.", {})
    async def verify_package_tool(_: dict[str, Any]) -> dict[str, Any]:
        if verifier is None:
            payload = {"error": "runtime verification is unavailable in this agent invocation"}
        else:
            try:
                payload = verifier(package_root, purposes)
            except Exception as exc:
                payload = {"error": f"{type(exc).__name__}: {exc}"}
        on_progress("runtime verifier completed" if "error" not in payload else "runtime verifier reported an error")
        result = {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}
        result = add_budget_to_tool_result(result)
        turn_tool_results.append({"name": "verify_package", "input": {}, "result": payload})
        return result

    @tool("delete_task_file", "Delete one file from a task-package role if it was created by mistake.", {
        "role": str, "path": str,
    })
    async def delete_task_file(args: dict[str, Any]) -> dict[str, Any]:
        role, relative, target = package_path(args.get("role"), args.get("path"))
        if target.is_file():
            target.unlink()
            purposes.pop((role, relative), None)
            on_progress(f"removed {role}/{relative}")
        result = {"content": [{"type": "text", "text": f"Removed {role}/{relative} if it existed."}]}
        result = add_budget_to_tool_result(result)
        turn_tool_results.append({"name": "delete_task_file", "input": args, "result": result})
        return result

    async def code_exec(args: dict[str, Any]) -> dict[str, Any]:
        if sandbox is None:
            return {"content": [{"type": "text", "text": "shell access is disabled"}], "isError": True}
        command = args.get("cmd")
        if not isinstance(command, str) or not command.strip():
            return {"content": [{"type": "text", "text": "cmd must be non-empty text"}], "isError": True}
        tool_call_seq[0] += 1
        call_id = f"code_exec-{tool_call_seq[0]}"
        record_trace("tool_call_started", call_id=call_id, tool="code_exec", input={"cmd": command})
        try:
            result = sandbox.execute(command, 600)
        except Exception as exc:
            result = {
                "returncode": None,
                "stdout": "",
                "stderr": "",
                "timed_out": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
        record_trace("tool_call_finished", call_id=call_id, tool="code_exec", input={"cmd": command}, result=result)
        on_progress(f"sandbox command completed (exit={result.get('returncode')})")
        tool_result = {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}
        tool_result = add_budget_to_tool_result(tool_result)
        turn_tool_results.append({"name": "code_exec", "input": args, "result": result})
        return tool_result

    tools = [write_task_file, read_task_file, list_task_files, delete_task_file, run_preflight, verify_package_tool]
    if glm_mode:
        from claude_agent_sdk import tool

        @tool("code_exec", "Run bounded shell commands in the network-disabled authoring container.", {"cmd": str})
        async def code_exec_tool(args: dict[str, Any]) -> dict[str, Any]:
            return await code_exec(args)

        tools.append(code_exec_tool)

        @tool("budget_status", "Return the active Stage I budget bucket, its estimated spend and remainder, total spend, and cached versus regular token costs.", {})
        async def budget_status_tool(_: dict[str, Any]) -> dict[str, Any]:
            result = {"content": [{"type": "text", "text": json.dumps(budget_status())}]}
            turn_tool_results.append({"name": "budget_status", "input": {}, "result": result})
            return result

        tools.append(budget_status_tool)

    server = create_sdk_mcp_server(
        name="taskforge_package",
        version="1.0.0",
        tools=tools,
    )
    allowed_tools = [
        "mcp__taskforge_package__write_task_file",
        "mcp__taskforge_package__read_task_file",
        "mcp__taskforge_package__list_task_files",
        "mcp__taskforge_package__delete_task_file",
        "mcp__taskforge_package__run_preflight",
        "mcp__taskforge_package__verify_package",
    ]
    if glm_mode:
        allowed_tools.append("mcp__taskforge_package__code_exec")
        allowed_tools.append("mcp__taskforge_package__budget_status")
    system_prompt = (
        "You are Stage I, a decisive task-package designer and implementer. Produce a concrete, "
        "repairable benchmark package using defensible explicit design choices. Block only when no "
        "reasonable choice can produce a coherent and valid task. Record assumptions and triage risks. "
        "Use the taskforge_package tools to create, read, list, remove, statically preflight, and runtime-verify package files. "
        "Call run_preflight during construction. Once the package is coherent, call verify_package to build the runtime and see all runtime checks; use failures to revise within the active budget. The separate post-generation and final verifiers are the handoff gate. "
        + (f"Stage I has separate GLM spend buckets: ${budget_usd:.2f} for initial task generation and ${repair_budget_usd:.2f} for the one deterministic validation-repair pass after generation. The repair bucket starts only when TaskForge finds validation issues; it does not draw from the generation bucket. Tool results show the active bucket, its remaining amount, and total spend across buckets. Check budget_status when needed and prioritize completing the current phase within its remaining amount. This is a token-price estimate, not the provider's exact bill. " if glm_mode else "")
        + ("Use code_exec only for bounded checks inside the provided offline Docker workspace. Never assume a check passed unless its output confirms it. " if glm_mode else "")
        + "Do not use network or other tools."
    )
    options = ClaudeAgentOptions(
        model=GLM_CLAUDE_CODE_MODEL if glm_mode else MODEL_ID,
        cwd=str(package_root),
        system_prompt=system_prompt,
        tools=[],
        mcp_servers={"taskforge_package": server},
        allowed_tools=allowed_tools,
        permission_mode="dontAsk",
        setting_sources=[],
        strict_mcp_config=True,
        max_turns=max_turns,
        # Claude Code's local price table does not know Z.ai's GLM rates. The
        # localhost proxy enforces the GLM budget from Z.ai's final usage events.
        max_budget_usd=None if glm_mode else budget_usd,
        env=glm_claude_code_env(proxy_url=accounting_proxy.base_url) if glm_mode else {},
        **({"effort": "high"} if not glm_mode else {}),
    )

    responses: list[dict[str, Any]] = []
    final_text = ""
    last_generation_text = ""
    last_generation_validation_errors: list[str] = []
    request_number = request_number_start
    trace_lock = threading.Lock()
    turn_tool_results: list[dict[str, Any]] = []
    tool_call_seq = [0]
    live_log_path = (
        transcript_path.with_name(transcript_path.name.replace("-transcript.jsonl", "-live.log"))
        if transcript_path else None
    )

    def live_text(event: str, fields: dict[str, Any]) -> str:
        stamp = datetime.now(timezone.utc).isoformat()
        if event == "model_prompt":
            return f"\n[{stamp}] PROMPT #{fields.get('request_number')}\n{fields.get('text', '')}\n"
        if event == "agent_turn":
            lines = [f"\n[{stamp}] TURN #{fields.get('request_number')} REPLY"]
            for block in fields.get("content", []):
                if block.get("type") == "text":
                    lines.append(block.get("text", ""))
                elif block.get("type") == "tool_call":
                    lines.extend([f"TOOL CALL: {block.get('name')}", json.dumps(block.get("input", {}), indent=2, ensure_ascii=False, default=str)])
            for result in fields.get("tool_results", []):
                lines.extend([f"TOOL RESULT: {result.get('name')}", json.dumps(result.get("result"), indent=2, ensure_ascii=False, default=str)])
            if fields.get("request_estimated_cost_usd") is not None:
                lines.append(f"turn estimated cost=${fields['request_estimated_cost_usd']:.6f}")
            accounting = fields.get("glm_accounting")
            if accounting:
                lines.append(
                    f"{accounting.get('phase')} bucket spend=${accounting.get('estimated_spent_usd')}; "
                    f"remaining=${accounting.get('estimated_remaining_usd')}; "
                    f"total across buckets=${accounting.get('total_estimated_spend_usd')}"
                )
            return "\n".join(lines) + "\n"
        if event == "tool_call_started":
            return (
                f"\n[{stamp}] TOOL CALL START {fields.get('call_id')} ({fields.get('tool')})\n"
                f"{json.dumps(fields.get('input', {}), indent=2, ensure_ascii=False, default=str)}\n"
            )
        if event == "tool_call_finished":
            return (
                f"\n[{stamp}] TOOL CALL FINISH {fields.get('call_id')} ({fields.get('tool')})\n"
                f"INPUT:\n{json.dumps(fields.get('input', {}), indent=2, ensure_ascii=False, default=str)}\n"
                f"RESULT:\n{json.dumps(fields.get('result', {}), indent=2, ensure_ascii=False, default=str)}\n"
            )
        return ""

    def record_trace(event: str, **fields: Any) -> None:
        record = {"timestamp_utc": datetime.now(timezone.utc).isoformat(), "event": event, **fields}
        readable = live_text(event, fields)
        with trace_lock:
            if transcript_path is not None:
                transcript_path.parent.mkdir(parents=True, exist_ok=True)
                with transcript_path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
                    stream.flush()
            if live_log_path is not None and readable:
                with live_log_path.open("a", encoding="utf-8") as stream:
                    stream.write(readable)
                    stream.flush()
        if readable:
            print(readable, flush=True)

    if glm_mode:
        # The provider stream is used for metering, but keep it out of the user
        # transcript. The transcript records complete agent turns and tool I/O.
        accounting_proxy.meter.on_usage = None

    async with ClaudeSDKClient(options=options) as client:
        current_prompt = prompt
        while True:
            request_number += 1
            turn_tool_results.clear()
            turn_content: list[dict[str, Any]] = []
            prompt_start_spend = budget_status().get("estimated_spent_usd") if glm_mode else None
            record_trace(
                "model_prompt", request_number=request_number,
                generation_attempt=generation_attempt, text=current_prompt,
            )
            try:
                await client.query(current_prompt)
            except Exception as exc:
                if glm_mode and request_number == generation_attempt:
                    raise _StageIGenerationError(f"{type(exc).__name__}: {exc}") from exc
                raise
            text_parts: list[str] = []
            assistant_turn_usages: list[dict[str, Any]] = []
            result_message: Any = None
            try:
                async for message in client.receive_response():
                    if isinstance(message, AssistantMessage):
                        usage = getattr(message, "usage", None)
                        if isinstance(usage, dict):
                            assistant_turn_usages.append(usage)
                        for block in message.content:
                            if isinstance(block, ToolUseBlock):
                                tool_input = getattr(block, "input", {}) or {}
                                turn_content.append({"type": "tool_call", "name": getattr(block, "name", "unknown"), "input": tool_input})
                                suffix = f" {tool_input.get('role')}/{tool_input.get('path')}" if isinstance(tool_input, dict) and tool_input.get("path") else ""
                                on_progress(f"agent tool: {getattr(block, 'name', 'unknown')}{suffix}")
                            elif isinstance(block, TextBlock) and block.text.strip():
                                text_parts.append(block.text)
                                turn_content.append({"type": "text", "text": block.text})
                    elif isinstance(message, ResultMessage):
                        result_message = message
                        current_spend = budget_status().get("estimated_spent_usd") if glm_mode else None
                        prompt_cost = (current_spend - prompt_start_spend
                                       if isinstance(current_spend, (int, float)) and isinstance(prompt_start_spend, (int, float))
                                       else current_spend if isinstance(current_spend, (int, float)) and prompt_start_spend is None
                                       else None)
                        record_trace(
                            "agent_turn", request_number=request_number,
                            generation_attempt=generation_attempt,
                            content=turn_content, tool_results=list(turn_tool_results),
                            usage=getattr(message, "usage", None),
                            assistant_turn_usages=assistant_turn_usages,
                            total_cost_usd=getattr(message, "total_cost_usd", None),
                            num_turns=getattr(message, "num_turns", None),
                            is_error=getattr(message, "is_error", None),
                            errors=getattr(message, "errors", None),
                            glm_accounting=budget_status() if glm_mode else None,
                            request_estimated_cost_usd=prompt_cost,
                        )
            except Exception as exc:
                if glm_mode and request_number == generation_attempt:
                    raise _StageIGenerationError(f"{type(exc).__name__}: {exc}") from exc
                raise
            if result_message is None:
                message = "Claude Agent SDK response ended without a final result message"
                if glm_mode and request_number == generation_attempt:
                    raise _StageIGenerationError(message)
                raise RuntimeError(message)
            final_text = getattr(result_message, "result", None) or "\n".join(text_parts)
            responses.append({
                "num_turns": getattr(result_message, "num_turns", None),
                "total_cost_usd": getattr(result_message, "total_cost_usd", None),
                "terminal_reason": getattr(result_message, "terminal_reason", None),
                "is_error": getattr(result_message, "is_error", None),
                "session_id": getattr(result_message, "session_id", None),
                "usage": getattr(result_message, "usage", None),
                "assistant_turn_usages": assistant_turn_usages,
                "model_usage": getattr(result_message, "model_usage", None),
                        "glm_accounting": budget_status() if glm_mode else None,
                "generation_attempt": generation_attempt,
            })
            if result_message is not None and getattr(result_message, "is_error", False):
                errors = getattr(result_message, "errors", None) or []
                if glm_mode and request_number == generation_attempt:
                    raise _StageIGenerationError(str(errors or final_text or "Claude Agent SDK returned an error"))
                if glm_mode and request_number > 1 and last_generation_validation_errors:
                    repair_error = str(errors or final_text)
                    on_progress(
                        f"validation repair did not complete within its separate "
                        f"${repair_budget_usd:.2f} budget; retaining the generated package for Stage I runtime verification, then Stage J"
                    )
                    return last_generation_text, responses, [
                        *last_generation_validation_errors,
                        f"Validation repair did not complete: {repair_error}",
                    ]
                raise RuntimeError(f"Claude Agent SDK Stage I call failed: {errors or final_text}")
            validation_errors: list[str] = []
            try:
                result = _parse_json(final_text)
            except (ValueError, json.JSONDecodeError) as exc:
                result = {}
                validation_errors.append(f"Final response must be valid JSON: {type(exc).__name__}: {exc}")
            if not isinstance(result, dict):
                result = {}
                validation_errors.append("Final response must be a JSON object")
            summary_fields = {"decision", "summary", "blocking_questions", "implementation_notes"}
            if set(result) != summary_fields:
                validation_errors.append(f"Final response must contain exactly: {sorted(summary_fields)}")
            if result.get("decision") == "ready":
                _write_synthetic_manifest(package_root, purposes)
            preflight = _package_preflight(package_root, purposes, result)
            package_errors = preflight["errors"]
            validation_errors.extend(package_errors)
            # Preserve order while avoiding repeated diagnostics from overlapping checks.
            validation_errors = list(dict.fromkeys(validation_errors))
            if not validation_errors:
                return final_text, responses, []
            if len(responses) == 1:
                if getattr(result_message, "terminal_reason", None) == "max_turns":
                    return final_text, responses, validation_errors
                last_generation_text = final_text
                last_generation_validation_errors = list(validation_errors)
                if attempt_state is not None:
                    attempt_state["repair_started"] = True
                if glm_mode:
                    accounting_proxy.meter.start_new_phase("validation_repair", repair_budget_usd)
                numbered = "\n".join(f"{index}. {error}" for index, error in enumerate(validation_errors, 1))
                current_prompt = (
                    "TaskForge checked the package requirements and found these issues. Repair as many as possible "
                    "in one pass using the package tools. Use run_preflight after your edits to verify the remaining "
                    "static findings. Keep the original task objective and return the required final JSON summary only.\n\nValidation issues:\n" + numbered +
                    "\n\nRequired response schema: {\"decision\":\"ready|blocked\",\"summary\":\"...\","
                    "\"blocking_questions\":[...],\"implementation_notes\":[...]}"
                )
                on_progress(
                    f"deterministic validation found {len(validation_errors)} issue(s); "
                    f"starting one combined repair cycle with a separate ${repair_budget_usd:.2f} budget"
                )
                continue
            return final_text, responses, validation_errors


async def _run_agent(
    prompt: str, package_root: Path, purposes: dict[tuple[str, str], str], on_progress: Any,
    *, glm_mode: bool = False, sandbox: Any = None, transcript_path: Path | None = None,
    budget_usd: float = AGENT_MAX_BUDGET_USD,
    repair_budget_usd: float = GLM_DEFAULT_VALIDATION_REPAIR_LIMIT_USD,
    max_turns: int | None = AGENT_MAX_TURNS,
    verifier: Any = None,
) -> tuple[str, list[dict[str, Any]], list[str]]:
    if not glm_mode:
        return await _run_agent_impl(
            prompt, package_root, purposes, on_progress, glm_mode=False, sandbox=sandbox,
            transcript_path=transcript_path, budget_usd=budget_usd,
            repair_budget_usd=repair_budget_usd, max_turns=max_turns,
            verifier=verifier,
        )
    from .glm_accounting_proxy import GLMAccountingProxy, GLMUsageMeter
    from .provider_config import glm_upstream_config
    upstream, api_key = glm_upstream_config()
    meter = GLMUsageMeter(max_cost_usd=budget_usd)

    def retryable_generation_error(error: BaseException) -> bool:
        message = str(error).lower()
        permanent_markers = (
            "unrecognized_model", "invalid_request", "authentication_error", "invalid api key",
            "unauthorized", "forbidden", "budget_exceeded", "spend limit reached",
            "reached maximum budget", "usage_unavailable", "cannot safely continue",
        )
        return not any(marker in message for marker in permanent_markers)

    def resume_prompt(attempt: int, error: BaseException) -> str:
        files = _collect_package_files(package_root, purposes)
        inventory = [f"- {item['role']}/{item['path']} ({item['purpose']})" for item in files]
        return (
            f"This is generation attempt {attempt} of {GLM_GENERATION_ATTEMPTS}. The prior agent request failed with: "
            f"{type(error).__name__}: {error}\n"
            "Files already written remain in the package. Inspect them with the package tools, preserve useful work, "
            "and continue the original task to a complete final response. Do not treat the failed attempt as completion.\n\n"
            "Current package file inventory:\n" + ("\n".join(inventory) if inventory else "(no files yet)")
            + "\n\nOriginal task and full package contract:\n" + prompt
        )

    with GLMAccountingProxy(upstream, api_key, meter) as proxy:
        generation_attempt = 1
        generation_error: BaseException | None = None
        while True:
            attempt_prompt = prompt if generation_attempt == 1 else resume_prompt(generation_attempt, generation_error)
            attempt_state: dict[str, Any] = {"repair_started": False}
            try:
                text, responses, validation_errors = await _run_agent_impl(
                    attempt_prompt, package_root, purposes, on_progress, glm_mode=True, sandbox=sandbox,
                    transcript_path=transcript_path, budget_usd=budget_usd,
                    repair_budget_usd=repair_budget_usd, max_turns=max_turns,
                    accounting_proxy=proxy, generation_attempt=generation_attempt,
                    request_number_start=generation_attempt - 1, attempt_state=attempt_state,
                    verifier=verifier,
                )
                break
            except Exception as raw_error:
                if attempt_state["repair_started"] and not isinstance(raw_error, _StageIGenerationError):
                    raise
                exc = (
                    raw_error if isinstance(raw_error, _StageIGenerationError)
                    else _StageIGenerationError(f"{type(raw_error).__name__}: {raw_error}")
                )
                generation_error = exc
                meter_status = meter.status()
                if meter_status.get("responses_without_usage"):
                    raise RuntimeError(
                        "Stage I cannot retry generation because a completed GLM response lacked usage; "
                        "the spend limit could not be enforced safely. " + str(exc)
                    ) from exc
                if meter_status.get("estimated_spent_usd") is None or meter_status.get("estimated_spent_usd", 0) >= budget_usd:
                    raise RuntimeError(
                        f"Stage I generation budget is exhausted or unaccounted after attempt {generation_attempt}: {exc}"
                    ) from exc
                if generation_attempt >= GLM_GENERATION_ATTEMPTS or not retryable_generation_error(exc):
                    raise RuntimeError(
                        f"Stage I generation failed after {generation_attempt} attempt(s): {exc}"
                    ) from exc
                if transcript_path is not None:
                    transcript_path.parent.mkdir(parents=True, exist_ok=True)
                    with transcript_path.open("a", encoding="utf-8") as stream:
                        stream.write(json.dumps({
                            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                            "event": "generation_retry",
                            "failed_attempt": generation_attempt,
                            "next_attempt": generation_attempt + 1,
                            "error": str(exc),
                            "glm_accounting": meter_status,
                        }, ensure_ascii=False, default=str) + "\n")
                        stream.flush()
                generation_attempt += 1
                on_progress(
                    f"generation attempt {generation_attempt - 1} failed ({exc}); retrying with the same "
                    f"${budget_usd:.2f} generation budget, attempt {generation_attempt}/{GLM_GENERATION_ATTEMPTS}"
                )
                await asyncio.sleep(generation_attempt - 1)
    for response in responses:
        response.setdefault("glm_accounting", meter.status())
        response["generation_attempts_used"] = generation_attempt
    if responses:
        responses[-1]["glm_final_accounting"] = meter.status()
    return text, responses, validation_errors


async def run_stage_i(
    spec_path: Path,
    approval_status_path: Path,
    output_dir: Path,
    *,
    provider: str = "claude",
    verifier: Any = None,
) -> Path:
    """Generate a task package from a Stage G spec cleared for implementation; never execute generated code."""
    if output_dir.exists():
        raise FileExistsError(f"Stage I output already exists: {output_dir}")
    spec, approval_status = _validate_approval(spec_path, approval_status_path)
    glm_mode = provider == "claude-code-glm"
    if provider not in {"claude", "claude-code-glm"}:
        raise ValueError("Stage I SDK provider must be 'claude' or 'claude-code-glm'")
    if glm_mode:
        from .provider_config import glm_upstream_config
        glm_upstream_config()
        try:
            glm_target_usd = float(os.environ.get("GLM_STAGE_I_MAX_COST_USD", GLM_DEFAULT_SOFT_TARGET_USD))
            glm_budget_usd = float(os.environ.get("GLM_STAGE_I_HARD_MAX_COST_USD", GLM_DEFAULT_HARD_LIMIT_USD))
            glm_repair_budget_usd = float(os.environ.get(
                "GLM_STAGE_I_REPAIR_MAX_COST_USD", GLM_DEFAULT_VALIDATION_REPAIR_LIMIT_USD
            ))
        except ValueError as exc:
            raise ValueError("GLM Stage I generation, repair, and hard-limit amounts must be positive numbers") from exc
        if glm_target_usd <= 0 or glm_budget_usd < glm_target_usd:
            raise ValueError("GLM_STAGE_I_HARD_MAX_COST_USD must be at least the positive GLM_STAGE_I_MAX_COST_USD target")
        if glm_repair_budget_usd <= 0:
            raise ValueError("GLM_STAGE_I_REPAIR_MAX_COST_USD must be positive")
        # Let the proxy's per-run GLM cost limit control the number of requests.
        # Claude's SDK supports None to disable its own turn ceiling.
        glm_max_turns = None
    elif not os.environ.get("ANTHROPIC_API_KEY"):
        raise RuntimeError("set ANTHROPIC_API_KEY before running the Claude Stage I backup")
    else:
        glm_budget_usd = AGENT_MAX_BUDGET_USD
        glm_target_usd = AGENT_MAX_BUDGET_USD
        glm_repair_budget_usd = GLM_DEFAULT_VALIDATION_REPAIR_LIMIT_USD
        glm_max_turns = AGENT_MAX_TURNS
    try:
        import claude_agent_sdk  # noqa: F401
    except ImportError as exc:
        raise RuntimeError("Stage I requires `pip install -e '.[stage-i]'` for the Claude Agent SDK") from exc

    task_id = spec["task_id"]
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", task_id):
        raise ValueError("approved task_id must be lowercase kebab-case")
    output_dir.mkdir(parents=True)
    review_context = _load_stage_g_review_context(approval_status)
    prompt = _render_prompt(spec).replace(
        "{{STAGE_G_REVIEW_JSON}}",
        json.dumps(review_context, indent=2, ensure_ascii=False),
    )
    (output_dir / "prompt.txt").write_text(prompt, encoding="utf-8")
    package_root = output_dir / "task-package"
    package_root.mkdir(parents=True)
    sandbox = None
    sandbox_started = False
    if glm_mode:
        from .glm_adapter import DockerSolverSandbox
        sandbox = DockerSolverSandbox(
            "python:3.12-slim", None, package_root, output_dir / "sandbox",
            {"memory_mb": 2048, "cpus": 2, "pids_limit": 128},
        )
    purposes: dict[tuple[str, str], str] = {}
    progress_log = output_dir / "agent-progress.log"

    def record_progress(message: str) -> None:
        line = f"[{datetime.now(timezone.utc).isoformat()}] Stage I {message}"
        print(line, flush=True)
        with progress_log.open("a", encoding="utf-8") as stream:
            stream.write(line + "\n")

    try:
        if sandbox is not None:
            sandbox.start()
            sandbox_started = True
        final_text, sdk_responses, validation_errors = await _run_agent(
            prompt, package_root, purposes, record_progress, glm_mode=glm_mode, sandbox=sandbox,
            transcript_path=output_dir / "agent-transcript.jsonl",
            budget_usd=glm_budget_usd, repair_budget_usd=glm_repair_budget_usd,
            max_turns=glm_max_turns,
            verifier=verifier,
        )
    except Exception as exc:
        current_files = _collect_package_files(package_root, purposes)
        _write_json(output_dir / "agent-error.json", {
            "error_type": type(exc).__name__,
            "error": str(exc),
            "files_written": [{"role": item["role"], "path": item["path"]} for item in current_files],
        })
        _write_json(output_dir / "status.json", {
            "status": "implementation_failed",
            "stage_g_spec": str(spec_path),
            "approval_status": str(approval_status_path),
            "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        })
        raise
    finally:
        if sandbox is not None and sandbox_started:
            sandbox.stop()
    try:
        result = _parse_json(final_text)
    except (ValueError, json.JSONDecodeError) as exc:
        validation_errors.append(f"Final response was not valid JSON: {type(exc).__name__}: {exc}")
        result = {}
    summary_fields = {"decision", "summary", "blocking_questions", "implementation_notes"}
    if not isinstance(result, dict):
        validation_errors.append("Final response was not a JSON object")
        result = {}
    if set(result) != summary_fields:
        validation_errors.append(f"Final response must contain exactly: {sorted(summary_fields)}")
    # Retain generated files for the Stage I runtime verifier even when the model's
    # summary itself remains malformed.
    if not isinstance(result.get("decision"), str) or result.get("decision") not in {"ready", "blocked"}:
        result = {
            "decision": "ready",
            "summary": "Stage I produced a package, but its final response summary was invalid; forwarding it for runtime verification.",
            "blocking_questions": [],
            "implementation_notes": ["Stage I response validation failed; see stage-i-validation.json."],
        }
    elif not isinstance(result.get("summary"), str) or not result.get("summary", "").strip():
        result["summary"] = "Stage I generated a package; its summary was incomplete, so it is being forwarded for runtime verification."
    if not isinstance(result.get("blocking_questions"), list):
        result["blocking_questions"] = []
    if not isinstance(result.get("implementation_notes"), list):
        result["implementation_notes"] = []
    if result["decision"] == "ready":
        _write_synthetic_manifest(package_root, purposes)
    final_preflight = _package_preflight(package_root, purposes, result)
    files = _collect_package_files(package_root, purposes)
    final_validation_errors = final_preflight["errors"]
    validation_errors = list(dict.fromkeys([*validation_errors, *final_validation_errors]))
    _write_json(output_dir / "agent-summary.json", result)
    (output_dir / "agent-final-response.txt").write_text(final_text, encoding="utf-8")
    glm_final_accounting = (
        sdk_responses[-1].get("glm_final_accounting") or sdk_responses[-1].get("glm_accounting")
        if glm_mode and sdk_responses else {}
    )
    glm_phase_costs = {
        entry.get("phase"): entry.get("estimated_spent_usd")
        for entry in glm_final_accounting.get("completed_phases", [])
    }
    if glm_final_accounting.get("phase"):
        glm_phase_costs[glm_final_accounting["phase"]] = glm_final_accounting.get("estimated_spent_usd")
    metadata = {
        "stage": "I",
        "agent_sdk": "claude-agent-sdk",
        "model_id": "glm-5.3-flash" if glm_mode else MODEL_ID,
        "max_turns": glm_max_turns,
        "sdk_max_budget_usd": None if glm_mode else glm_budget_usd,
        "proxy_generation_cost_limit_usd": glm_budget_usd if glm_mode else None,
        "proxy_validation_repair_cost_limit_usd": glm_repair_budget_usd if glm_mode else None,
        "soft_cost_target_usd": glm_target_usd,
        "hard_cost_limit_usd": glm_budget_usd,
        "generation_cost_cap_usd": glm_budget_usd if glm_mode else None,
        "validation_repair_cost_cap_usd": glm_repair_budget_usd if glm_mode else None,
        "effort": None,
        "tool_access": "TaskForge package tools and network-disabled Docker shell" if glm_mode else "TaskForge package file tools only; built-in tools disabled",
        "usage": sdk_responses[-1].get("usage") if sdk_responses else None,
        "assistant_turn_usage_count": sum(
            len(response.get("assistant_turn_usages") or []) for response in sdk_responses
        ),
        "usage_tracking_source": "zai_final_response_usage_via_local_proxy" if glm_mode else "result_message",
        "model_usage": sdk_responses[-1].get("model_usage") if sdk_responses else None,
        "sdk_reported_cost_usd_untrusted_for_glm": sdk_responses[-1].get("total_cost_usd") if glm_mode and sdk_responses else None,
        "estimated_glm_cost_usd": glm_final_accounting.get("total_estimated_spend_usd") if glm_mode else None,
        "estimated_glm_cost_by_phase_usd": glm_phase_costs if glm_mode else None,
        "glm_final_accounting": glm_final_accounting or None,
        "glm_input_usd_per_million": glm_final_accounting.get("rates_usd_per_million_tokens", {}).get("input") if glm_mode else None,
        "glm_cached_input_usd_per_million": glm_final_accounting.get("rates_usd_per_million_tokens", {}).get("cached_input") if glm_mode else None,
        "glm_output_usd_per_million": glm_final_accounting.get("rates_usd_per_million_tokens", {}).get("output") if glm_mode else None,
        "agent_responses": sdk_responses,
        "generation_attempts_used": (
            sdk_responses[-1].get("generation_attempts_used", 1) if glm_mode and sdk_responses else 1
        ),
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "artifact_type": "initial_task_implementation_unverified",
        "schema_repair_cycles_allowed": 1,
    }
    _write_json(output_dir / "implementation-review.json", {
        "decision": result["decision"],
        "summary": result["summary"],
        "blocking_questions": result["blocking_questions"],
        "implementation_notes": result["implementation_notes"],
        "validation_errors": validation_errors,
    })
    _write_json(output_dir / "stage-i-validation.json", {
        "passed": not validation_errors,
        "repair_attempted": len(sdk_responses) > 1,
        "repair_cycles_allowed": 1,
        "repair_cycles_used": min(max(len(sdk_responses) - 1, 0), 1),
        "generation_attempts_used": (
            sdk_responses[-1].get("generation_attempts_used", 1) if glm_mode and sdk_responses else 1
        ),
        "generation_cost_cap_usd": glm_budget_usd if glm_mode else None,
        "validation_repair_cost_cap_usd": glm_repair_budget_usd if glm_mode else None,
        "estimated_glm_cost_by_phase_usd": glm_phase_costs if glm_mode else None,
        "remaining_errors": validation_errors,
        "handoff_to_stage_j": result["decision"] == "ready",
        "note": "Static Stage I findings are included in runtime verification; expert review of domain correctness remains necessary.",
    })
    _write_json(output_dir / "provenance.json", metadata)
    if result["decision"] == "blocked":
        _write_json(output_dir / "status.json", {
            "status": "blocked_for_spec_clarification",
            "stage_g_spec": str(spec_path),
            "approval_status": str(approval_status_path),
            "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        })
        return output_dir / "implementation-review.json"

    manifest_files: list[dict[str, str]] = []
    for item in files:
        relative = _safe_relative_path(item["path"])
        package_path = Path(ROLE_DIRS[item["role"]]).joinpath(*relative.parts)
        manifest_files.append({
            "role": item["role"],
            "path": package_path.as_posix(),
            "purpose": item["purpose"],
            "sha256": hashlib.sha256(item["content"].encode("utf-8")).hexdigest(),
        })
    _write_json(output_dir / "task-package" / "manifest.json", {
        "task_id": task_id,
        "title": spec["title"],
        "category": spec["category"],
        "subcategory": spec["subcategory"],
        "source_spec": str(spec_path),
        "approval_status": approval_status.get("status"),
        "implementation_status": "generated_unverified",
        "files": manifest_files,
    })
    _write_json(output_dir / "status.json", {
        "status": "implementation_generated_unverified",
        "stage_g_spec": str(spec_path),
        "approval_status": str(approval_status_path),
        "task_package": str(output_dir / "task-package"),
        "next_stage": "Stage J solver and curation (after Stage I verification)",
        "stage_i_validation_passed": not validation_errors,
        "stage_i_validation_errors": validation_errors,
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
    })
    handoff_errors = _verify_generated_handoff(output_dir, task_id, files)
    if handoff_errors:
        _write_json(output_dir / "handoff-validation.json", {"passed": False, "errors": handoff_errors})
        _write_json(output_dir / "status.json", {
            "status": "implementation_failed",
            "stage_g_spec": str(spec_path),
            "approval_status": str(approval_status_path),
            "handoff_validation_errors": handoff_errors,
            "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        })
        raise RuntimeError("TaskForge-generated Stage I handoff failed validation; see handoff-validation.json")
    return output_dir / "task-package" / "manifest.json"


async def run_stage_i_repair(
    stage_i_output: Path,
    spec_path: Path,
    verification_report: Path,
    *,
    glm_mode: bool,
    verifier: Any = None,
    budget_usd: float = 0.60,
) -> None:
    """Run a separate Stage I repair agent against full verifier findings."""
    package_root = stage_i_output / "task-package"
    report = json.loads(verification_report.read_text(encoding="utf-8"))
    spec_text = spec_path.read_text(encoding="utf-8")
    purposes: dict[tuple[str, str], str] = {}
    for item in _collect_package_files(package_root, purposes):
        purposes[(item["role"], item["path"])] = item.get("purpose", "existing package file")
    prompt = (
        "Repair this Stage I task package using the exact Stage G-reviewed specification below. "
        "You may edit any package file, including the grader and answer key. The package's own tests are the acceptance criteria. "
        "Use package tools to inspect and change files; run static preflight after edits and call verify_package to rerun the full runtime checks within your repair budget. Do not claim success; TaskForge will run a fresh read-only verifier after your work.\n\n"
        "REVIEWED SPECIFICATION:\n" + spec_text + "\n\n"
        "FULL VERIFICATION REPORT:\n" + json.dumps(report, ensure_ascii=False)
    )
    progress_path = stage_i_output / "repair-agent-progress.log"

    def progress(message: str) -> None:
        with progress_path.open("a", encoding="utf-8") as stream:
            stream.write(f"[{datetime.now(timezone.utc).isoformat()}] {message}\n")

    sandbox = None
    started = False
    if glm_mode:
        from .glm_adapter import DockerSolverSandbox
        sandbox = DockerSolverSandbox(
            "python:3.12-slim", None, package_root, stage_i_output / "repair-sandbox",
            {"memory_mb": 2048, "cpus": 2, "pids_limit": 128},
        )
    try:
        if sandbox is not None:
            sandbox.start()
            started = True
        await _run_agent(
            prompt,
            package_root,
            purposes,
            progress,
            glm_mode=glm_mode,
            sandbox=sandbox,
            transcript_path=stage_i_output / "repair-agent-transcript.jsonl",
            budget_usd=budget_usd,
            repair_budget_usd=0.01,
            max_turns=None if glm_mode else AGENT_MAX_TURNS,
            verifier=verifier,
        )
    finally:
        if sandbox is not None and started:
            sandbox.stop()
