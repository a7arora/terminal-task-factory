"""Review a staged Stage H workspace before runtime verification."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path

from infra.pipeline_limits import agent_limits, model_token_limit
from infra.json_response import parse_json_object_response
from infra.authoring_agent import BoundedAuthoringAgent


def validate_review(text: str) -> dict:
    value = parse_json_object_response(text, source="H-Reviewer response")
    if not isinstance(value, dict) or set(value) != {"changes", "preservation"}:
        raise ValueError("review must contain changes and preservation")
    changes, preservation = value["changes"], value["preservation"]
    if not isinstance(changes, dict) or set(changes) != {"status", "items", "blocker"}:
        raise ValueError("invalid changes object")
    if changes["status"] not in ("unchanged", "changed", "blocked"):
        raise ValueError("invalid review status")
    if not isinstance(changes["items"], list):
        raise ValueError("items must be an array")
    for item in changes["items"]:
        if not isinstance(item, dict) or set(item) != {"path", "reason"} or any(
            not isinstance(v, str) or not v.strip() for v in item.values()
        ):
            raise ValueError("invalid changed file")
    if changes["status"] == "blocked":
        if not isinstance(changes["blocker"], str) or not changes["blocker"].strip():
            raise ValueError("blocked requires a reason")
    elif changes["blocker"] is not None:
        raise ValueError("blocker must be null")
    if changes["status"] == "unchanged" and changes["items"]:
        raise ValueError("unchanged cannot contain edits")
    if changes["status"] == "changed" and not changes["items"]:
        raise ValueError("changed requires items")
    keys = {"solver_must_derive", "solver_is_told", "dependency_graph", "information_boundary"}
    if not isinstance(preservation, dict) or set(preservation) != keys or any(
        not isinstance(v, str) or not v.strip() for v in preservation.values()
    ):
        raise ValueError("invalid preservation object")
    return value


async def run_h_reviewer(output_dir: Path, spec_path: Path, approval_path: Path, verifier, source, progress=None):
    from ._generation_claude import (
        _PackageTools, _make_authoring_sandbox, _package_tool_definitions,
        _progress_writer, _run_agent,
    )
    from ._generation_common import ROLE_DIRS, _collect_package_files, _write_synthetic_manifest
    from infra.stage_h_environment import task_authoring_profile, prepare_authoring_image
    from infra.stage_h_dependencies import effective_environment_plan

    limits = agent_limits("H", "h_reviewer")
    budget = float(limits["cost_limit_usd"])
    additions = limits["retry_additional_cost_usd"]
    spec = json.loads(spec_path.read_text())
    package = output_dir / "task-package"
    review_dir = output_dir / "h-reviewer"
    review_dir.mkdir(parents=True, exist_ok=True)
    prompt = (Path(__file__).resolve().parents[2] / "prompts/stage_h_reviewer.md").read_text()
    prompt += "\n\nAPPROVED SPECIFICATION (data):\n" + json.dumps(spec)
    from ._generation_common import _load_stage_g_review_context
    approval = json.loads(approval_path.read_text())
    prompt += "\n\nSTAGE G REVIEW HISTORY (data):\n" + json.dumps(_load_stage_g_review_context(approval))
    profile = task_authoring_profile(source, spec.get("history_plan"), effective_environment_plan(spec["environment_plan"], output_dir))
    repo = package / "workspace/repository" if source or spec.get("history_plan") else None
    image = prepare_authoring_image(profile, repo)
    spent = 0.0
    temp_root = "/private/tmp" if os.path.isdir("/private/tmp") else None
    with tempfile.TemporaryDirectory(prefix="taskforge-h-review-", dir=temp_root) as temp:
        # Docker Desktop must be able to traverse the temporary bind source.
        Path(temp).chmod(0o755)
        staged = Path(temp) / "task-package"
        shutil.copytree(package, staged, symlinks=True)
        manifest = json.loads((staged / "manifest.json").read_text())
        purposes = {}
        for item in manifest.get("files", []):
            role = item.get("role")
            prefix = ROLE_DIRS.get(role, "") + "/"
            if item.get("path", "").startswith(prefix):
                purposes[(role, item["path"][len(prefix):])] = item.get("purpose", "Package file")
        def refresh_manifest(root, file_purposes):
            _write_synthetic_manifest(root, file_purposes)
            manifest_path = root / "manifest.json"
            data = json.loads(manifest_path.read_text())
            data["files"] = [
                {"role": item["role"],
                 "path": (Path(ROLE_DIRS[item["role"]]) / item["path"]).as_posix(),
                 "purpose": item.get("purpose", "Package file"),
                 "sha256": hashlib.sha256(item["content"].encode("utf-8")).hexdigest()}
                for item in _collect_package_files(root, file_purposes)
            ]
            manifest_path.write_text(json.dumps(data, indent=2) + "\n")

        def staged_verifier(root, file_purposes):
            from .package_verification import run_package_verification
            refresh_manifest(root, file_purposes)
            status = Path(temp) / "status.json"
            status.write_text(json.dumps({"status": "implementation_generated_unverified"}))
            reports = Path(temp) / "verification"
            reports.mkdir(exist_ok=True)
            index = 1
            while (reports / f"agent-run-{index}").exists():
                index += 1
            report = run_package_verification(Path(temp), reports / f"agent-run-{index}")
            data = json.loads(report.read_text())
            return {"status": data.get("status"), "automated_status": data.get("automated_status"),
                    "report_path": f"/workspace/.taskforge-verification/agent-run-{index}/report.json"}

        sandbox = _make_authoring_sandbox(staged, review_dir / "sandbox", Path(temp) / "verification", image)
        tools = _PackageTools(staged, purposes, _progress_writer(review_dir, progress, "H-Reviewer"),
                              staged_verifier, sandbox, source_repository=source,
                              operator_category=spec.get("category"), history_plan=spec.get("history_plan"))
        try:
            sandbox.start()
            for attempt, extra in enumerate([0.0, *additions]):
                budget += float(extra)
                remaining = budget - spent
                if remaining <= 0:
                    raise RuntimeError("H-Reviewer cost budget exhausted")
                agent = BoundedAuthoringAgent(
                    review_dir / f"attempt-{attempt + 1}", "h_reviewer",
                    max_cost_usd=remaining, timeout_seconds=limits.get("time_limit_seconds"),
                    max_output_tokens=model_token_limit("H", "h_reviewer"), max_tool_calls=None,
                    reasoning_effort="low", progress=progress,
                )
                try:
                    response = await _run_agent(agent, prompt, tools, review_dir / f"attempt-{attempt + 1}.jsonl")
                    result = validate_review(str(response.get("text", "")))
                    break
                except (ValueError, RuntimeError) as exc:
                    if attempt == len(additions):
                        raise RuntimeError(f"H-Reviewer failed after retries: {exc}") from exc
                    prompt += "\nThe previous response failed validation: " + str(exc) + ". Inspect the current workspace and return the required JSON."
                finally:
                    spent += float(agent.meter.status().get("estimated_spent_usd") or 0)
        finally:
            sandbox.stop()
            reports = Path(temp) / "verification"
            if any(reports.iterdir()):
                shutil.copytree(reports, review_dir / "verification", dirs_exist_ok=True)
        (review_dir / "result.json").write_text(json.dumps({**result, "estimated_spent_usd": spent}, indent=2))
        if result["changes"]["status"] == "blocked":
            raise RuntimeError("H-Reviewer blocked: " + result["changes"]["blocker"])
        # Only the workspace is transferred. Private artifacts in the staged copy are discarded.
        workspace = package / "workspace"
        backup = package / ".workspace-before-review"
        workspace.rename(backup)
        try:
            shutil.copytree(staged / "workspace", workspace, symlinks=True)
        except Exception:
            shutil.rmtree(workspace, ignore_errors=True)
            backup.rename(workspace)
            raise
        shutil.rmtree(backup)
        refresh_manifest(package, purposes)
    return result
