"""Stage I: solve, score, reflect, attribute, and repair a verified task package."""
from __future__ import annotations

from stages.stage_i.objective_assessment import substantive_solve_count, validate_objective_assessments

import hashlib
import json
import os
import re
import shutil
import time
import difflib
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from infra.setup_diagnostics import InfrastructureError, raise_for_runtime_error
from infra.backends.sandbox import DockerSandbox
from .claude_code_solver import ClaudeCodeSolverAgent
from ..stage_h.package_verification import (
    grade_stage_i_submission,
    grade_stage_i_workspace_snapshot,
    run_package_verification,
)
from ._repair_agent import RefinementRepairAgent
from ._judge_agent import RefinementJudgeAgent
from ._timeline import build_trial_timeline
from infra.pipeline_limits import agent_limits
from infra.repository_source import repository_tree_manifest
from infra.json_response import parse_json_object_response
from infra.calibration import (
    CALIBRATION_CHECKS, JudgeReport, calibration_metadata,
    load_domain_verifier_slice, load_generator_playbook, load_judge_rubric,
)
from ..stage_h._generation_common import ROLE_DIRS

MAX_VERIFICATION_ROUNDS = 4
ROUND_TRANSITION_WAIT_SECONDS = 120
STAGE_I_ENTRY_WAIT_SECONDS = ROUND_TRANSITION_WAIT_SECONDS
WHEELHOUSE_CREATION_WAIT_SECONDS = 120
SOLVER_TRIALS_PER_ROUND = 3
MIN_SOLVED_TRIALS_FOR_HARDENING = 1
_SOLVER_LIMITS = agent_limits("I", "solver")
_JUDGE_LIMITS = agent_limits("I", "judge")
_REPAIR_LIMITS = agent_limits("I", "reviser")
SOLVER_TIMEOUT_SECONDS = _SOLVER_LIMITS["time_limit_seconds"]
JUDGE_TIMEOUT_SECONDS = _JUDGE_LIMITS["time_limit_seconds"]
REPAIR_TIMEOUT_SECONDS = _REPAIR_LIMITS["time_limit_seconds"]


def _wait_before_next_round(
    completed_round: int,
    progress: Callable[[dict[str, Any]], None],
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Pause after a revision so the next round's package is visible to Docker."""
    if not 1 <= completed_round < MAX_VERIFICATION_ROUNDS:
        raise ValueError(
            f"completed_round must be 1..{MAX_VERIFICATION_ROUNDS - 1}"
        )
    next_round = completed_round + 1
    progress({
        "stage": f"I/round-{completed_round}/reviser",
        "state": "waiting",
        "message": (
            f"Waiting {ROUND_TRANSITION_WAIT_SECONDS} seconds before Round "
            f"{next_round} package verification and image build"
        ),
    })
    sleep(ROUND_TRANSITION_WAIT_SECONDS)


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _package_tree_sha256(directory: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(item for item in directory.rglob("*") if item.is_file()):
        relative = path.relative_to(directory).as_posix().encode("utf-8")
        digest.update(relative + b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _json_from_text(text: str) -> Any:
    return parse_json_object_response(text, source='Stage I response')


def _prompt(name: str) -> str:
    path = Path(__file__).resolve().parents[2] / "prompts" / name
    return path.read_text(encoding="utf-8")


def _replace(template: str, values: dict[str, str]) -> str:
    return re.sub(r"\{([A-Z0-9_]+)\}", lambda match: values.get(match.group(1), match.group(0)), template)


def _read_text_files(root: Path, *, limit: int = 60_000) -> list[dict[str, str]]:
    found = []
    remaining = limit
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        if path.suffix.lower() not in {".txt", ".md", ".json", ".csv", ".yaml", ".yml", ".py", ".sh", ".toml", ".ini"}:
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        excerpt = content[:remaining]
        found.append({"path": path.relative_to(root).as_posix(), "content": excerpt})
        remaining -= len(excerpt)
        if remaining <= 0:
            break
    return found


def _compact(value: Any, string_limit: int = 6000) -> Any:
    if isinstance(value, str):
        return value if len(value) <= string_limit else value[:string_limit] + "\n...[truncated in model review context]"
    if isinstance(value, list):
        return [_compact(item, string_limit) for item in value]
    if isinstance(value, dict):
        return {key: _compact(item, string_limit) for key, item in value.items()}
    return value


def _copy_verification_evidence_for_judge(
    report_path: Path, report: dict[str, Any], judge_workspace: Path
) -> None:
    """Give the judge both a compact context summary and full report artifacts."""
    judge_workspace.mkdir(parents=True, exist_ok=True)
    shutil.copy2(report_path, judge_workspace / "stage-i-verification.json")
    markdown_path = report_path.with_suffix(".md")
    if markdown_path.is_file():
        shutil.copy2(markdown_path, judge_workspace / "stage-i-verification.md")
    _write_json(judge_workspace / "stage-i-verification-summary.json", _compact(report))


def _accept_verifiable_round_without_revision(
    *, verifiable: bool, solved_count: int, judge_response_warnings: list[str],
) -> bool:
    """Accept verifiable moderate or hard packages when the judge response is complete."""
    return verifiable and 0 <= solved_count < SOLVER_TRIALS_PER_ROUND and not judge_response_warnings


def _should_start_new_idea(
    *, round_index: int, next_action: str | None,
) -> bool:
    """Honor the judge's choice while another round remains."""
    return round_index in (1, 2, 3) and next_action == "new_idea"



def _run_round_trials(run_trial: Callable[[int], dict[str, Any]], count: int) -> dict[int, dict[str, Any]]:
    """Run isolated trials concurrently and return results in trial-index order."""
    if count <= 0:
        return {}
    with ThreadPoolExecutor(max_workers=count) as executor:
        results = executor.map(run_trial, range(1, count + 1))
        return dict(enumerate(results, start=1))


def _trial_outcome_class(trial: dict[str, Any]) -> str:
    if trial.get("infrastructure_error") or trial.get("infra_error"):
        return "infra_error"
    return "solved" if trial.get("rubric_pass") is True else "policy_fail"


def _judge_calibration_context(version: str | None, domain: str) -> str:
    if version is None:
        return ""
    return load_judge_rubric() + "\n\n" + load_domain_verifier_slice(domain)


def _judge_response_warnings(result: dict[str, Any]) -> list[str]:
    """Describe questionable judge output for the reviser without rejecting it."""
    warnings: list[str] = []
    allowed_fields = {
        "verifiable", "grading_issues", "task_issues", "summary", "verifiability_findings",
        "difficulty_findings", "revision_brief", "calibration_report",
        "next_action", "new_idea_brief", "objective_assessments", "difficulty_findings_summary",
        "agent_status", "error", "model", "harness",
        "elapsed_seconds", "time_limit_seconds", "max_cost_usd", "estimated_glm_cost_usd",
        "glm_accounting", "glm_rate_limit_events", "glm_rate_limit_failure", "tool_calls",
        "assistant_turn_usage_count", "agent_result", "sandbox", "sandbox_stop", "transcript",
        "json_repair_agent",
    }
    try:
        validate_objective_assessments(result.get("objective_assessments"), SOLVER_TRIALS_PER_ROUND)
    except ValueError as exc:
        warnings.append(str(exc))
    unexpected = sorted(set(result) - allowed_fields)
    if unexpected:
        warnings.append("Judge returned unexpected fields: " + ", ".join(unexpected))
    forbidden = {"difficulty", "observed_difficulty", "solved_trial_count", "trial_count", "recommendation"}
    returned_forbidden = sorted(forbidden.intersection(result))
    if returned_forbidden:
        warnings.append("Judge returned pipeline-owned fields: " + ", ".join(returned_forbidden))
    if not isinstance(result.get("summary"), str) or not result["summary"].strip():
        warnings.append("Judge summary is missing or not a non-empty string.")
    if not isinstance(result.get("revision_brief"), str):
        warnings.append("Judge revision_brief is missing or not a string.")
    if result.get("next_action") not in {"revise_current", "new_idea"}:
        warnings.append("Judge next_action must be 'revise_current' or 'new_idea'.")
    new_idea_brief = result.get("new_idea_brief")
    if not isinstance(new_idea_brief, str):
        warnings.append("Judge new_idea_brief is missing or not a string.")
    elif result.get("next_action") == "new_idea" and not new_idea_brief.strip():
        warnings.append("Judge new_idea_brief is empty despite recommending a new idea.")
    try:
        JudgeReport.from_dict(result.get("calibration_report"))
    except (TypeError, ValueError) as exc:
        warnings.append(f"Judge calibration_report is invalid: {exc}")
    verifiable = result.get("verifiable")
    grading_issues = result.get("grading_issues")
    task_issues = result.get("task_issues")
    if not isinstance(verifiable, bool):
        warnings.append("Judge verifiable value is missing or not boolean.")
    if not isinstance(grading_issues, bool):
        warnings.append("Judge grading_issues value is missing or not boolean.")
    if not isinstance(task_issues, bool):
        warnings.append("Judge task_issues value is missing or not boolean.")
    if all(isinstance(value, bool) for value in (verifiable, grading_issues, task_issues)):
        if verifiable != (not grading_issues and not task_issues):
            warnings.append("Judge verifiable conflicts with grading_issues/task_issues.")
    if isinstance(result.get("revision_brief"), str) and not result["revision_brief"].strip():
        if verifiable is not True:
            warnings.append("Judge revision_brief is empty although the package has verifiability issues.")
    findings = result.get("verifiability_findings")
    if not isinstance(result.get("difficulty_findings_summary"), str) or not result["difficulty_findings_summary"].strip():
        warnings.append("Judge difficulty_findings_summary must be a non-empty string.")
    difficulty_findings = result.get("difficulty_findings")
    if not isinstance(findings, list):
        warnings.append("Judge verifiability_findings is missing or not an array.")
    if not isinstance(difficulty_findings, list) or not difficulty_findings:
        warnings.append("Judge difficulty_findings is missing, not an array, or empty.")
    if isinstance(findings, list):
        categories = [item.get("category") for item in findings if isinstance(item, dict)]
        if grading_issues is True and not any(category in ("Rubric", "Grader") for category in categories):
            warnings.append("grading_issues has no matching Rubric/Grader finding.")
        if task_issues is True and not any(category in ("Task", "Workspace") for category in categories):
            warnings.append("task_issues has no matching Task/Workspace finding.")
        if grading_issues is False and any(category in ("Rubric", "Grader") for category in categories):
            warnings.append("A Rubric/Grader finding conflicts with grading_issues=false.")
        if task_issues is False and any(category in ("Task", "Workspace") for category in categories):
            warnings.append("A Task/Workspace finding conflicts with task_issues=false.")
        if (grading_issues is True or task_issues is True) and not findings:
            warnings.append("Issue flags are true but verifiability_findings is empty.")
        if grading_issues is False and task_issues is False and findings:
            warnings.append("Verifiability findings exist while both issue flags are false.")
        seen_ids: set[str] = set()
        for index, finding in enumerate(findings):
            if not isinstance(finding, dict):
                warnings.append(f"Verifiability finding {index} is not an object.")
                continue
            finding_id = finding.get("finding_id")
            if not isinstance(finding_id, str) or not finding_id.strip() or finding_id in seen_ids:
                warnings.append(f"Verifiability finding {index} has a missing or duplicate finding_id.")
            elif isinstance(finding_id, str):
                seen_ids.add(finding_id)
            if finding.get("category") not in ("Task", "Rubric", "Workspace", "Grader"):
                warnings.append(f"Verifiability finding {index} has an unrecognized category.")
            if not isinstance(finding.get("summary"), str) or not finding["summary"].strip():
                warnings.append(f"Verifiability finding {index} has no summary.")
            evidence = finding.get("evidence")
            if not isinstance(evidence, list) or not evidence or any(
                not isinstance(item, dict)
                or any(not isinstance(item.get(key), str) or not item[key].strip()
                       for key in ("source", "reference", "quote_or_value"))
                for item in evidence
            ):
                warnings.append(f"Verifiability finding {index} has missing or malformed evidence.")
    if isinstance(difficulty_findings, list):
        for index, finding in enumerate(difficulty_findings):
            if not isinstance(finding, dict) or not isinstance(finding.get("summary"), str) or not finding["summary"].strip():
                warnings.append(f"Difficulty finding {index} is missing a summary.")
                continue
            evidence = finding.get("evidence")
            if not isinstance(evidence, list) or not evidence or any(
                not isinstance(item, dict)
                or any(not isinstance(item.get(key), str) or not item[key].strip()
                       for key in ("source", "reference", "quote_or_value"))
                for item in evidence
            ):
                warnings.append(f"Difficulty finding {index} has missing or malformed evidence.")
    return warnings


def _solver_trace_for_review(path: Path) -> str:
    trace = _read_json(path)
    if not isinstance(trace, list):
        return json.dumps(trace, ensure_ascii=False)
    # Include every event while clipping large command output; the unabridged trace remains on disk.
    compacted = []
    for event in trace:
        if event.get("type") == "tool":
            result = event.get("result", {})
            compacted.append({
                "type": "tool", "name": event.get("name"),
                "arguments": _compact(event.get("arguments", {}), 200),
                "result": {key: _compact(result.get(key), 300) for key in ("returncode", "timed_out", "stdout", "stderr", "error", "accepted", "status") if key in result},
            })
        else:
            calls = event.get("tool_calls", [])
            compacted.append({
                "type": event.get("type"), "call_index": event.get("call_index"),
                "content": _compact(event.get("content"), 500),
                "tool_calls": [{"id": call.get("id"), "name": (call.get("function") or {}).get("name"),
                                "arguments": _compact((call.get("function") or {}).get("arguments"), 250)} for call in calls],
                "finish_reason": event.get("finish_reason"),
            })
    return json.dumps(compacted, ensure_ascii=False)


def _package_evidence(package: Path) -> dict[str, Any]:
    task_prompt = package / "workspace" / "task" / "task_prompt.md"
    if not task_prompt.is_file():
        # Accept the alternate single-file convention and make the failure explicit otherwise.
        candidates = list((package / "workspace").glob("**/task_prompt.md"))
        if len(candidates) == 1:
            task_prompt = candidates[0]
        else:
            raise ValueError("Stage I requires workspace/task/task_prompt.md in the Stage H task package")
    rubric_path = package / "authoring" / "rubric.json"
    rubric = _read_json(rubric_path)
    _validate_rubric(rubric)
    synthetic_root = package / "workspace" / "synthetic"
    manifest_path = synthetic_root / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError("Stage I requires workspace/synthetic/manifest.json")
    synthetic_manifest = _read_json(manifest_path)
    if not isinstance(synthetic_manifest, dict) or set(synthetic_manifest) != {"version", "files"} or synthetic_manifest.get("version") != 1 or not isinstance(synthetic_manifest.get("files"), list):
        raise ValueError("synthetic manifest must have version 1 and a files array")
    declared: dict[str, str] = {}
    for item in synthetic_manifest["files"]:
        if not isinstance(item, dict) or set(item) != {"path", "sha256"}:
            raise ValueError("synthetic manifest entries must contain exactly path and sha256")
        relative, digest = item["path"], item["sha256"]
        if not isinstance(relative, str) or not relative or relative in declared or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("synthetic manifest contains an invalid or duplicate path/hash")
        target = (synthetic_root / relative).resolve()
        if not target.is_relative_to(synthetic_root.resolve()) or not target.is_file() or _sha(target) != digest:
            raise ValueError(f"synthetic manifest hash/path verification failed for {relative!r}")
        declared[relative] = digest
    actual = {p.relative_to(synthetic_root).as_posix(): _sha(p) for p in synthetic_root.rglob("*") if p.is_file() and p != manifest_path}
    if declared != actual:
        raise ValueError("synthetic manifest must cover exactly the companion files present")
    workspace_files = _read_text_files(package / "workspace")
    parsed_paths = {item["path"] for item in workspace_files}
    workspace_paths = [p.relative_to(package / "workspace").as_posix()
                       for p in sorted((package / "workspace").rglob("*"))
                       if p.is_file() and not p.is_symlink() and not p.relative_to(package / "workspace").as_posix().startswith("deliverable/")]
    for relative in workspace_paths:
        if relative not in parsed_paths:
            workspace_files.append({"path": relative, "content": "[binary or unsupported format; path is available to the solver but Stage I did not parse its contents]"})
    return {
        "task_prompt": task_prompt.read_text(encoding="utf-8"),
        "rubric": rubric,
        "workspace_files": workspace_files,
        "workspace_paths": workspace_paths,
        "private": {
            "reference_solution": _read_text_files(package / "solutions" / "reference"),
            "grader": _read_text_files(package / "grader"),
            "authoring": _read_text_files(package / "authoring"),
        },
    }


def _copy_repair_snapshot(root: Path, package: Path, solver_dir: Path, evidence_files: dict[str, Any]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(package, root / "package", symlinks=True)
    if solver_dir.is_dir():
        shutil.copytree(solver_dir, root / "solver-evidence", symlinks=True)
    else:
        (root / "solver-evidence").mkdir()
    for name, value in evidence_files.items():
        _write_json(root / "review-evidence" / name, value)


def _write_workspace_diff(before: Path, after: Path, out_dir: Path) -> list[dict[str, Any]]:
    """Persist a reviewable package/evidence diff, including hashes for binary changes."""
    changed: list[dict[str, Any]] = []
    patch_lines: list[str] = []
    before_files = {p.relative_to(before).as_posix(): p for p in before.rglob("*") if p.is_file() and not p.is_symlink()}
    after_files = {p.relative_to(after).as_posix(): p for p in after.rglob("*") if p.is_file() and not p.is_symlink()}
    for relative in sorted(before_files.keys() | after_files.keys()):
        left, right = before_files.get(relative), after_files.get(relative)
        old = left.read_bytes() if left else b""
        new = right.read_bytes() if right else b""
        if old == new:
            continue
        entry: dict[str, Any] = {
            "path": relative,
            "change": "added" if left is None else "deleted" if right is None else "modified",
            "before_sha256": hashlib.sha256(old).hexdigest() if left else None,
            "after_sha256": hashlib.sha256(new).hexdigest() if right else None,
        }
        try:
            old_text, new_text = old.decode("utf-8"), new.decode("utf-8")
        except UnicodeDecodeError:
            old_text = new_text = ""
        if len(old) <= 2_000_000 and len(new) <= 2_000_000 and (old_text or new_text or (not old and not new)):
            diff = list(difflib.unified_diff(old_text.splitlines(True), new_text.splitlines(True),
                                             fromfile=f"before/{relative}", tofile=f"after/{relative}"))
            patch_lines.extend(diff)
        changed.append(entry)
    out_dir.mkdir(parents=True, exist_ok=True)
    _write_json(out_dir / "workspace-diff.json", {"changed_files": changed})
    (out_dir / "workspace-diff.patch").write_text("".join(patch_lines), encoding="utf-8")
    return changed


def _refresh_package_manifest(package: Path, original_manifest: dict[str, Any]) -> None:
    """Refresh package hashes while retaining valid reviser-authored task metadata."""
    prior = {entry.get("path"): entry for entry in original_manifest.get("files", []) if isinstance(entry, dict)}
    entries: list[dict[str, str]] = []
    for role, relative_root in ROLE_DIRS.items():
        root = package / relative_root
        for path in sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink()):
            relative = path.relative_to(package).as_posix()
            if role == "solver_visible" and relative.startswith("workspace/deliverable/"):
                continue
            old = prior.get(relative, {})
            entries.append({
                "role": role,
                "path": relative,
                "purpose": old.get("purpose", "Added or updated during Stage I package repair."),
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            })
    manifest = dict(original_manifest)
    candidate_manifest_path = package / "manifest.json"
    candidate_manifest = _read_json(candidate_manifest_path) if candidate_manifest_path.is_file() else {}
    if not isinstance(candidate_manifest, dict):
        raise ValueError("revised task-package manifest must contain a JSON object")
    # These fields describe the benchmark itself and may change when the reviser
    # changes its identity or target capability. Keep provenance/status fields
    # from TaskForge's original handoff, and always rebuild the file inventory.
    for field in ("task_id", "title", "category", "subcategory"):
        value = candidate_manifest.get(field, original_manifest.get(field))
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"revised task-package manifest {field} must be non-empty text")
        manifest[field] = value.strip()
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", manifest["task_id"]):
        raise ValueError("revised task-package manifest task_id must be lowercase kebab-case")
    manifest["files"] = entries
    _write_json(package / "manifest.json", manifest)


def _validate_score(report: Any, rubric: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(report, dict) or not isinstance(report.get("rubric_scores"), list):
        raise ValueError("Stage I score report must contain rubric_scores array")
    scores = report["rubric_scores"]
    if len(scores) != len(rubric):
        raise ValueError("Stage I score report must contain exactly one result per rubric item")
    for index, (entry, item) in enumerate(zip(scores, rubric)):
        if entry.get("rubric_item_index") != index or entry.get("score") != item["score"] or entry.get("criterion") != item["criterion"]:
            raise ValueError(f"Stage I score report did not echo rubric item {index} correctly")
        award = entry.get("awarded_score")
        if not isinstance(award, int) or isinstance(award, bool):
            raise ValueError(f"Stage I award for item {index} must be an integer")
        if item["score"] > 0 and not 0 <= award <= item["score"]:
            raise ValueError(f"Stage I award for positive item {index} is out of range")
        if item["score"] < 0 and not item["score"] <= award <= 0:
            raise ValueError(f"Stage I penalty award for item {index} is out of range")
        entry["satisfied"] = award == item["score"] if item["score"] > 0 else award == 0
    return scores


def _score_with_package_grader(grader_run: dict[str, Any], rubric: list[dict[str, Any]]) -> dict[str, Any]:
    """Convert the deterministic package grader result into rubric scores.

    New graders can attach rubric_item_indices to each check for item-level
    scoring. Existing packages without complete mappings retain a conservative
    binary package verdict: the grader must pass for positive rubric items to
    receive credit. Sonnet does not assign or adjust these scores.
    """
    if grader_run.get("status") != "completed" or not isinstance(grader_run.get("grader_result"), dict):
        raise RuntimeError(f"Stage I package grader did not complete: {grader_run.get('grader_protocol_error') or grader_run.get('error') or 'invalid grader result'}")
    grader_result = grader_run["grader_result"]
    checks = grader_result["checks"]
    mapped: dict[int, list[dict[str, Any]]] = {i: [] for i in range(len(rubric))}
    fully_mapped = bool(checks)
    for check in checks:
        indexes = check.get("rubric_item_indices")
        if (not isinstance(indexes, list) or not indexes
                or any(not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < len(rubric) for i in indexes)
                or len(set(indexes)) != len(indexes)):
            fully_mapped = False
            continue
        for index in indexes:
            mapped[index].append(check)
    fully_mapped = fully_mapped and all(mapped.values())
    scores = []
    for index, item in enumerate(rubric):
        associated = mapped[index] if fully_mapped else checks
        item_passed = all(check["passed"] for check in associated) if fully_mapped else grader_result["passed"]
        if item["score"] > 0:
            awarded = item["score"] if item_passed else 0
        else:
            # A failed overall grader does not prove that a penalty condition
            # occurred; only mapped failed checks can award the penalty.
            penalty_triggered = fully_mapped and any(not check["passed"] for check in associated)
            awarded = item["score"] if penalty_triggered else 0
        reasons = "; ".join(f"{check['name']}: {check['reason']}" for check in associated)
        scores.append({
            "rubric_item_index": index,
            "criterion": item["criterion"],
            "score": item["score"],
            "awarded_score": awarded,
            "satisfied": awarded == item["score"] if item["score"] > 0 else awarded == 0,
            "rationale": reasons or "No package-grader check was available for this criterion.",
            "grader_checks": [check["name"] for check in associated],
        })
    scoring = {
        "scoring_method": "stage_h_package_grader",
        "grader_passed": grader_result["passed"],
        "grader_checks": checks,
        "rubric_mapping_mode": "per_item" if fully_mapped else "overall_grader_verdict",
        "rubric_scores": scores,
        "rationale": "Scores are derived deterministically from the Stage H package grader; no language model assigned or changed rubric points.",
    }
    _validate_score(scoring, rubric)
    return scoring


def _validate_rubric(rubric: Any) -> None:
    if not isinstance(rubric, list) or not rubric:
        raise ValueError("Stage I repair must leave a non-empty ordered rubric array")
    for index, item in enumerate(rubric):
        if not isinstance(item, dict) or set(item) != {"score", "criterion", "required", "tags"}:
            raise ValueError(f"repaired rubric item {index} has an invalid schema")
        if not isinstance(item["score"], int) or isinstance(item["score"], bool) or item["score"] == 0:
            raise ValueError(f"repaired rubric item {index} needs a non-zero integer score")
        if not isinstance(item["criterion"], str) or not item["criterion"].strip():
            raise ValueError(f"repaired rubric item {index} needs criterion text")
        if not isinstance(item["required"], bool) or not isinstance(item["tags"], list):
            raise ValueError(f"repaired rubric item {index} has invalid required/tags fields")
        if any(not isinstance(tag, str) or not tag.strip() for tag in item["tags"]):
            raise ValueError(f"repaired rubric item {index} tags must be non-empty strings")


def run_refinement_loop(stage_h_output: Path, output_dir: Path | None = None, lineage_memory: Path | None = None,
                progress: Callable[[dict[str, Any]], None] | None = None,
                max_rounds: int = MAX_VERIFICATION_ROUNDS, round_offset: int = 0,
                experience_memory_path: Path | None = None,
                initial_wait_seconds: int = 0,
                preverified_report_path: Path | None = None,
                calibration_version: str | None = "v1",
                new_idea_callback: Callable[[int, str, Path], Path] | None = None,
                idea_id_getter: Callable[[], str] | None = None) -> Path:
    """Run three solver trials, judge the package, and revise it for validity or difficulty."""
    stage_h_output = stage_h_output.resolve()
    output_dir = (output_dir or stage_h_output / "stage-i").resolve()
    if not 1 <= max_rounds <= MAX_VERIFICATION_ROUNDS or not 0 <= round_offset < MAX_VERIFICATION_ROUNDS:
        raise ValueError(f"max_rounds must be 1..{MAX_VERIFICATION_ROUNDS} and round_offset must be 0..{MAX_VERIFICATION_ROUNDS - 1}")
    if max_rounds + round_offset > MAX_VERIFICATION_ROUNDS:
        raise ValueError("max_rounds plus round_offset cannot exceed the four-round Stage I limit")
    if output_dir.exists():
        raise FileExistsError(f"Stage I output already exists: {output_dir}")
    status = _read_json(stage_h_output / "status.json")
    if status.get("status") not in {"implementation_useable", "implementation_verified"}:
        raise ValueError("Stage I requires a Stage H package that passed final verification")

    preverified_report: dict[str, Any] | None = None
    if preverified_report_path is not None:
        preverified_report_path = preverified_report_path.resolve()
        preverified_report = _read_json(preverified_report_path)
        if preverified_report.get("automated_status") != "passed" or preverified_report.get("useable", True) is not True:
            raise ValueError("Cannot reuse Stage I verification without an automated pass")
        recorded_source = preverified_report.get("stage_h_output")
        if not isinstance(recorded_source, str) or Path(recorded_source).resolve() != stage_h_output:
            raise ValueError("Preverified report belongs to a different Stage H snapshot")
        package_path = stage_h_output / "task-package"
        if _package_tree_sha256(package_path) != preverified_report.get("package_tree_sha256"):
            raise ValueError("Stage H package changed since the preverified report was produced")
        exported = preverified_report.get("image_export", {}).get("archive")
        runtime_image = preverified_report.get("image_build", {}).get("runtime_image", {})
        if not isinstance(exported, str) or not Path(exported).is_file():
            raise ValueError("Preverified runtime image archive is missing")
        expected_archive_sha256 = runtime_image.get("archive_sha256")
        if not isinstance(expected_archive_sha256, str) or _sha(Path(exported)) != expected_archive_sha256:
            raise ValueError("Preverified runtime image archive failed its recorded SHA-256 check")
        if not isinstance(runtime_image.get("tag"), str) or not runtime_image["tag"]:
            raise ValueError("Preverified report is missing its runtime image tag")

    output_dir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {
        "stage": "I", "started_at_utc": datetime.now(timezone.utc).isoformat(),
        "stage_h_output": str(stage_h_output), "status": "failed", "rounds": [],
        "concept_pivots": [],
        "solver_trials_per_round": SOLVER_TRIALS_PER_ROUND,
        "difficulty_thresholds": {"hard": "0/3 valid trials solved", "moderate": "1/3 or 2/3 valid trials solved", "easy": "3/3 valid trials solved"},
        "stage_h_validation_passed": status.get("stage_h_validation_passed", True),
        "stage_h_validation_errors": status.get("stage_h_validation_errors", []),
    }
    working_i = output_dir / "working-stage-h"
    shutil.copytree(stage_h_output, working_i, symlinks=True, ignore=shutil.ignore_patterns("verification", "stage-i"))
    working_package = working_i / "task-package"
    lineage_memory = (lineage_memory or output_dir / "lineage-memory.json").resolve()
    lineage_memory.parent.mkdir(parents=True, exist_ok=True)
    existing_lineage = _read_json(lineage_memory) if lineage_memory.exists() else {"lineage_entries": []}
    lineage_entries = list(existing_lineage.get("lineage_entries", []))
    anchor_metadata_path = working_package / "workspace" / "anchors" / "metadata.json"
    anchor_metadata = _read_json(anchor_metadata_path) if anchor_metadata_path.exists() else {"anchors": []}
    package_manifest = _read_json(working_package / "manifest.json")
    task_id = package_manifest.get("task_id", "task")
    calibration_version = package_manifest.get("calibration_version", calibration_version)
    domain = f"{package_manifest.get('category', '')}/{package_manifest.get('subcategory', '')}"
    report.update({
        **calibration_metadata(calibration_version),
    })
    trial_cost_limit = float(_SOLVER_LIMITS["cost_limit_usd"])
    judge_cost_limit = float(_JUDGE_LIMITS["cost_limit_usd"])
    repair_cost_limit = float(_REPAIR_LIMITS["cost_limit_usd"])

    progress_lock = threading.RLock()
    def safe_progress(event: dict[str, Any]) -> None:
        if progress:
            with progress_lock:
                progress(event)

    def scoped_progress(round_index: int, component: str) -> Callable[[dict[str, Any]], None]:
        def emit(event: dict[str, Any]) -> None:
            scoped = dict(event)
            scoped["stage"] = f"I/round-{round_index}/{component}"
            scoped["message"] = f"round {round_index}/{MAX_VERIFICATION_ROUNDS}: {scoped.get('message', '')}"
            safe_progress(scoped)
        return emit

    glm_solver_spend_usd = 0.0
    glm_judge_spend_usd = 0.0
    glm_reviser_spend_usd = 0.0
    revision_count = 0
    candidate_versions: list[dict[str, Any]] = []
    selected_version: dict[str, Any] | None = None
    final_disposition: str | None = None
    try:
        for local_round_index in range(1, max_rounds + 1):
            round_index = local_round_index + round_offset
            round_dir = output_dir / f"round-{round_index}"
            round_dir.mkdir()
            # Give Docker an immutable package path for this round. Replacing
            # working_i/task-package in place after a revision can leave a
            # host-to-VM bind-mount layer looking at the old directory entry.
            round_stage_h = round_dir / "working-stage-h"
            shutil.copytree(working_i, round_stage_h, symlinks=True)
            round_working_package = round_stage_h / "task-package"
            if preverified_report is None:
                safe_progress({"stage": f"I/round-{round_index}", "state": "started",
                               "message": f"Stage I refinement round {round_index}/{MAX_VERIFICATION_ROUNDS}: verifying package"})
                verification_path = run_package_verification(
                    round_stage_h, round_dir / "verification", progress=safe_progress, require_verified_status=True,
                    stage_label="I", wheelhouse_wait_seconds=WHEELHOUSE_CREATION_WAIT_SECONDS,
                )
                verification_report = _read_json(verification_path)
            else:
                verification_path = preverified_report_path
                verification_report = preverified_report
                safe_progress({"stage": f"I/round-{round_index}", "state": "started",
                               "message": "Reusing the hash-matched verified package and runtime image; starting solver trials"})
            if verification_report.get("infrastructure_error"):
                raise InfrastructureError(verification_report["infrastructure_error"])
            if verification_report.get("automated_status") != "passed" or verification_report.get("useable", True) is not True:
                details = [
                    str(attempt["error"])
                    for attempt in verification_report.get("image_build_attempts", [])
                    if isinstance(attempt, dict) and attempt.get("error")
                ]
                detail = "; ".join(details) or str(verification_report.get("error") or verification_report.get("summary") or "")
                raise RuntimeError(f"Stage I requires a useable package before solver trials: {detail}")
            exported = verification_report.get("image_export", {}).get("archive")
            if not exported:
                docker_details: list[str] = []
                for attempt in verification_report.get("image_build_attempts", []):
                    if not isinstance(attempt, dict):
                        continue
                    result_candidates = [attempt.get("base_image_pull"), attempt.get("offline_build_result")]
                    acquisition = attempt.get("dependency_acquisition")
                    if isinstance(acquisition, dict):
                        result_candidates.append(acquisition.get("download_result"))
                    for result in result_candidates:
                        if isinstance(result, dict) and result.get("returncode") not in (0, None):
                            detail = result.get("stderr") or result.get("stdout")
                            if isinstance(detail, str) and detail.strip():
                                docker_details.append(detail.strip()[-2000:])
                detail_text = f"; Docker detail: {docker_details[-1]}" if docker_details else ""
                raise RuntimeError(
                    f"Stage I verification did not export a runnable image: "
                    f"{verification_report.get('summary', verification_report.get('error'))}{detail_text}"
                )
            evidence = _package_evidence(round_working_package)
            package_workspace = round_working_package / "workspace"
            refs = "\n".join(
                f"- /workspace/{item['path']}" for item in evidence["workspace_files"]
                if item["path"] != "task/task_prompt.md"
            ) or "- No additional solver-visible reference files."
            solver_prompt = _replace(_prompt("stage_i_solver.md"), {
                "REFERENCE_FILES": refs,
                "SOLVER_TIME_LIMIT": f"{SOLVER_TIMEOUT_SECONDS // 3600} hours" if SOLVER_TIMEOUT_SECONDS % 3600 == 0 else f"{SOLVER_TIMEOUT_SECONDS // 60} minutes",
                "SOLVER_TOOLS": (
                    "- code_exec(cmd): run a shell command in /workspace (10-minute command limit).\n"
                    f"- time_remaining(): report elapsed and remaining time against the {SOLVER_TIMEOUT_SECONDS // 3600}-hour attempt deadline.\n"
                    "- finish(summary, files): submit existing absolute paths under /workspace/deliverable/.\n"
                    "- abandon(reason): report a truly blocking missing input or incoherent task.\n"
                    "If no finish is accepted before the attempt ends, Stage I grades the entire final workspace snapshot; a passing snapshot counts as a solved trial."
                ),
                "TASK_PROMPT": evidence["task_prompt"],
            })
            image_tag = verification_report["image_build"]["runtime_image"]["tag"]
            image_archive = Path(exported)
            sandbox_policy = verification_report.get("sandbox_policy", {})

            def run_trial(trial_index: int, *, max_turns: int | None = None,
                          trial_label: str | None = None) -> dict[str, Any]:
                trial_dir = round_dir / f"trial-{trial_index}"
                trial_dir.mkdir()
                trial_workspace = trial_dir / "workspace"
                shutil.copytree(package_workspace, trial_workspace, symlinks=True)
                trial_workspace = trial_workspace.resolve()
                deliverable = trial_workspace / "deliverable"
                if deliverable.exists():
                    shutil.rmtree(deliverable)
                deliverable.mkdir(parents=True)
                sandbox = DockerSandbox(
                    image_tag, image_archive, trial_workspace, trial_dir / "solver", sandbox_policy
                )
                trial = {"trial_index": trial_index, "workspace": str(trial_workspace), "status": "failed"}
                trial_progress = scoped_progress(round_index, f"solver-{trial_index}")
                trial_progress({"stage": "", "state": "started",
                                "message": trial_label or f"Solver attempt {trial_index}/{SOLVER_TRIALS_PER_ROUND} started concurrently; up to ${trial_cost_limit:.2f} and {SOLVER_TIMEOUT_SECONDS // 3600} hours"})
                solver_output = trial_dir / "solver_trajectories"
                glm = ClaudeCodeSolverAgent(
                    solver_output, sandbox, timeout_seconds=SOLVER_TIMEOUT_SECONDS,
                    max_budget_usd=trial_cost_limit, max_turns=max_turns, progress=trial_progress,
                ).run("You are an independent coding task solver. Follow the task and use only solver-visible files/tools.", solver_prompt)
                glm["trial_index"] = trial_index
                trial_status = "timed_out" if glm.get("timed_out") and not glm.get("finish") else glm.get("status", "failed")
                trial.update({"solver": glm, "status": trial_status,
                              "max_turns": max_turns,
                              "solver_result": str(solver_output / "result.json"),
                              "transcript": glm.get("transcript"),
                              "estimated_glm_cost_usd": glm.get("estimated_glm_cost_usd")})
                no_finish_infrastructure_error = None
                if (any(event.get("exhausted") for event in glm.get("glm_upstream_retry_events", []))
                        and not glm.get("finish")):
                    no_finish_infrastructure_error = "exhausted upstream or proxy recovery retries"
                error_text = str(glm.get("error") or "")
                if (error_text and not glm.get("finish")
                        and f"exceeded {SOLVER_TIMEOUT_SECONDS}s" not in error_text
                        and f"exceeded {SOLVER_TIMEOUT_SECONDS} seconds" not in error_text):
                    no_finish_infrastructure_error = f"agent/runtime error: {error_text}"
                try:
                    if glm.get("finish"):
                        deliverable_files = []
                        for raw_path in glm["finish"]["files"]:
                            path = Path(raw_path).resolve()
                            raw = path.read_bytes()
                            relative = path.relative_to(trial_workspace).as_posix()
                            try:
                                content = raw.decode("utf-8")
                            except UnicodeDecodeError:
                                content = f"[binary deliverable; {len(raw)} bytes; sha256={hashlib.sha256(raw).hexdigest()}]"
                            deliverable_files.append({"path": relative, "content": content[:60_000]})
                        _write_json(trial_dir / "deliverable.json", deliverable_files)
                        grader_run = grade_stage_i_submission(
                            round_stage_h, trial_workspace, glm["finish"]["files"], trial_dir / "grader",
                            docker_image=image_tag,
                        )
                        submission_mode = "finish"
                    else:
                        grader_run = grade_stage_i_workspace_snapshot(
                            round_stage_h, trial_workspace, trial_dir / "workspace-snapshot-grader",
                            docker_image=image_tag,
                        )
                        submission_mode = "workspace_snapshot"
                        deliverable_files = []
                        _write_json(trial_dir / "workspace-snapshot.json", {
                            "file_count": len(grader_run.get("submitted_files", [])),
                            "files": grader_run.get("submitted_files", []),
                            "workspace_sha256_before_grading": grader_run.get("workspace_sha256_before_grading"),
                            "grader": str(trial_dir / "workspace-snapshot-grader" / "result.json"),
                        })
                    raise_for_runtime_error(grader_run)
                    for step in (grader_run.get("build"), grader_run.get("grader_execution")):
                        if isinstance(step, dict):
                            raise_for_runtime_error(step)
                except InfrastructureError as exc:
                    trial.update({"status": "grader_infra_error", "outcome_class": "grader_infra_error",
                                  "grader_infra_error": exc.diagnostic, "infrastructure_error": str(exc),
                                  "rubric_pass": None})
                    _write_json(trial_dir / "trial-result.json", trial)
                    return trial
                scoring = _score_with_package_grader(grader_run, evidence["rubric"])
                rubric_scores = _validate_score(scoring, evidence["rubric"])
                rubric_pass = bool(scoring["grader_passed"] and all(item["satisfied"] for item in rubric_scores))
                _write_json(trial_dir / "scoring.json", scoring)
                trial.update({
                    "grader": str((trial_dir / ("grader" if submission_mode == "finish" else "workspace-snapshot-grader")) / "result.json"),
                    "scoring": str(trial_dir / "scoring.json"),
                    "grader_passed": scoring["grader_passed"],
                    "rubric_pass": rubric_pass,
                    "submission_mode": submission_mode,
                    "graded_after_timeout": bool(glm.get("timed_out") and submission_mode == "workspace_snapshot"),
                    "deliverable_files": deliverable_files,
                })
                if no_finish_infrastructure_error:
                    if rubric_pass:
                        trial["post_workspace_infrastructure_error"] = no_finish_infrastructure_error
                    else:
                        trial["infrastructure_error"] = no_finish_infrastructure_error
                        trial["infra_error"] = no_finish_infrastructure_error
                trial["outcome_class"] = _trial_outcome_class(trial)
                _write_json(trial_dir / "trial-result.json", trial)
                trial_progress({"stage": "", "state": "completed" if trial.get("rubric_pass") else "failed",
                                "message": f"Solver attempt ended status={trial['status']}; submission_mode={trial.get('submission_mode')}; graded_after_timeout={trial.get('graded_after_timeout')}; rubric_pass={trial['rubric_pass']}",
                                "artifact": str(trial_dir / "trial-result.json")})
                return trial

            trial_records = _run_round_trials(run_trial, SOLVER_TRIALS_PER_ROUND)
            for trial in trial_records.values():
                trial_dir = round_dir / f"trial-{trial['trial_index']}"
                transcript_path = trial.get("transcript")
                if isinstance(transcript_path, str) and Path(transcript_path).is_file():
                    timeline_path = build_trial_timeline(
                        Path(transcript_path), trial_dir / "timeline.md",
                        trial_index=trial["trial_index"],
                    )
                    trial["timeline"] = str(timeline_path)
                cost = trial.get("estimated_glm_cost_usd")
                if isinstance(cost, (int, float)) and cost >= 0:
                    glm_solver_spend_usd += float(cost)
                trial["estimated_cumulative_solver_cost_usd"] = glm_solver_spend_usd
                _write_json(trial_dir / "trial-result.json", trial)
            trials = list(trial_records.values())
            grader_errors = [trial["grader_infra_error"] for trial in trials if trial.get("grader_infra_error")]
            if grader_errors:
                report["rounds"].append({"round": round_index, "status": "grader_infra_error",
                                         "trials": trials, "grader_infra_error": grader_errors[0]})
                raise InfrastructureError(grader_errors[0])
            infrastructure_errors = [
                f"solver trial {trial['trial_index']}: {trial['infrastructure_error']}"
                for trial in trials if trial.get("infrastructure_error")
            ]
            if infrastructure_errors:
                raise RuntimeError("; ".join(infrastructure_errors) + "; the round is infrastructure-incomplete")
            rubric_pass_count = sum(bool(trial.get("rubric_pass")) for trial in trials)
            trials_summary = []
            for trial in trials:
                summary = {
                    key: trial.get(key) for key in (
                        "trial_index", "status", "grader_passed", "rubric_pass",
                        "submission_mode", "graded_after_timeout", "estimated_glm_cost_usd", "estimated_cumulative_solver_cost_usd",
                        "outcome_class", "infrastructure_error",
                    )
                }
                trial_root = f"/workspace/trials/trial-{trial['trial_index']}"
                summary.update({
                    "grader": f"{trial_root}/grader/result.json" if trial.get("grader") else None,
                    "scoring": f"{trial_root}/scoring.json" if trial.get("scoring") else None,
                    "solver_result": f"{trial_root}/solver/result.json" if trial.get("solver_result") else None,
                    "transcript": f"{trial_root}/solver/tool-transcript.json" if trial.get("transcript") else None,
                    "timeline": f"{trial_root}/timeline.md" if trial.get("timeline") else None,
                })
                trials_summary.append(summary)
            _write_json(round_dir / "trials.json", trials_summary)

            # The judge receives a writable experimental copy. Its changes never become the reviser's base.
            judge_workspace = round_dir / "judge-workspace"
            judge_workspace.mkdir()
            shutil.copytree(working_package, judge_workspace / "package", symlinks=True)
            for trial_index in range(1, SOLVER_TRIALS_PER_ROUND + 1):
                shutil.copytree(round_dir / f"trial-{trial_index}", judge_workspace / "trials" / f"trial-{trial_index}", symlinks=True)
            _copy_verification_evidence_for_judge(
                verification_path, verification_report, judge_workspace
            )
            judge_prompt = _replace(_prompt("stage_i_judge.md"), {
                "TASK_PROMPT": evidence["task_prompt"],
                "RUBRIC": json.dumps(evidence["rubric"], ensure_ascii=False),
                "TRIAL_SUMMARIES": json.dumps(trials_summary, ensure_ascii=False),
                "SOLVED_TRIAL_COUNT": str(rubric_pass_count),
                "TRIAL_COUNT": str(SOLVER_TRIALS_PER_ROUND),
                "STAGE_J_VERIFICATION": json.dumps(_compact(verification_report), ensure_ascii=False),
                "ROUND_INDEX": str(round_index),
                "CALIBRATION_JUDGE_CONTEXT": _judge_calibration_context(calibration_version, domain),
            })
            judge_sandbox = DockerSandbox(
                image_tag, image_archive, judge_workspace, round_dir / "judge-sandbox", sandbox_policy
            )
            safe_progress({"stage": f"I/round-{round_index}/judge", "state": "started",
                           "message": f"round {round_index}/{MAX_VERIFICATION_ROUNDS}: GLM judge evaluating all three solver trials; up to {JUDGE_TIMEOUT_SECONDS // 60} minutes and ${judge_cost_limit:.2f}"})
            judge_output = round_dir / "judge_trajectories"
            judge_result = RefinementJudgeAgent(
                judge_output, judge_sandbox, max_cost_usd=judge_cost_limit, operator_category=package_manifest.get("category"),
                timeout_seconds=JUDGE_TIMEOUT_SECONDS, progress=scoped_progress(round_index, "judge"),
            ).run(judge_prompt)
            if any(event.get("exhausted") for event in judge_result.get("glm_upstream_retry_events", [])):
                raise RuntimeError("Stage I judge exhausted upstream or proxy recovery retries; the round is infrastructure-incomplete")
            if judge_result.get("agent_status") != "completed":
                raise RuntimeError(judge_result.get("error") or "Stage I judge failed")
            judge_summary_source = judge_workspace / "judge-summary.md"
            if not judge_summary_source.is_file():
                raise RuntimeError("Stage I judge did not create the required Markdown artifact: /workspace/judge-summary.md")
            judge_summary_text = judge_summary_source.read_text(encoding="utf-8")
            judge_summary_bullets = [
                line for line in judge_summary_text.splitlines()
                if re.match(r"^-\s+\S", line)
            ]
            if not 10 <= len(judge_summary_bullets) <= 20:
                raise RuntimeError(
                    "Stage I judge-summary.md must contain 10 to 20 Markdown bullets using '- '"
                )
            (round_dir / "judge-summary.md").write_text(judge_summary_text, encoding="utf-8")
            if isinstance(judge_result.get("estimated_glm_cost_usd"), (int, float)):
                glm_judge_spend_usd += float(judge_result["estimated_glm_cost_usd"])

            # Difficulty and routing use the judge's objective assessment.
            # Never silently substitute the grader count for missing or uncertain judgments.
            solved_count = substantive_solve_count(judge_result.get("objective_assessments"), SOLVER_TRIALS_PER_ROUND)
            observed_difficulty = "hard" if solved_count == 0 else "easy" if solved_count == SOLVER_TRIALS_PER_ROUND else "moderate"
            judge_response_warnings = _judge_response_warnings(judge_result)
            calibration_report = JudgeReport.from_dict(judge_result["calibration_report"])
            _write_json(round_dir / "calibration-report.json", calibration_report.to_dict())
            verifiable = judge_result.get("verifiable") is True and not judge_response_warnings
            grading_issues = judge_result.get("grading_issues") is True
            task_issues = judge_result.get("task_issues") is True
            difficulty = observed_difficulty if verifiable else None
            reviser_judge_report = dict(judge_result)
            _write_json(round_dir / "judge-report.json", judge_result)
            safe_progress({"stage": f"I/round-{round_index}/judge", "state": "completed",
                           "message": f"round {round_index}/{MAX_VERIFICATION_ROUNDS}: verifiable={verifiable}; difficulty={difficulty or 'unscored'}; solved={solved_count}/{SOLVER_TRIALS_PER_ROUND}",
                           "artifact": str(round_dir / "judge-report.json")})

            round_record = {
                "round": round_index, "revision_count_before_round": revision_count,
                "idea_id": idea_id_getter() if idea_id_getter else "idea-01",
                "verification": str(verification_path), "trials": trials_summary,
                "verification_package_snapshot": str(round_stage_h.resolve()),
                "judge": str(round_dir / "judge-report.json"),
                "judge_result": str(judge_output / "result.json"),
                "judge_transcript": judge_result.get("transcript"),
                "verifiable": verifiable, "grading_issues": grading_issues, "task_issues": task_issues,
                "difficulty": difficulty,
                "observed_difficulty": observed_difficulty, "solved_trial_count": solved_count,
                "rubric_pass_count": rubric_pass_count, "objective_assessments": judge_result["objective_assessments"],
                "next_action": judge_result.get("next_action"),
                "new_idea_recommended": judge_result.get("next_action") == "new_idea",
                "new_idea_started": False,
                "trial_count": SOLVER_TRIALS_PER_ROUND,
                "judge_response_warnings": judge_response_warnings,
            }
            report["rounds"].append(round_record)

            if verifiable:
                candidate_dir = round_dir / "verifiable-candidate"
                shutil.copytree(working_package, candidate_dir, symlinks=True)
                candidate = {
                    "round": round_index, "difficulty": difficulty,
                    "solved_trial_count": solved_count, "rubric_pass_count": rubric_pass_count, "package": candidate_dir,
                    "stage_h_output": str(round_stage_h.resolve()),
                    "idea_id": idea_id_getter() if idea_id_getter else "idea-01",
                }
                candidate_versions.append(candidate)
                rank = {"hard": 3, "moderate": 2, "easy": 1}[difficulty]
                if selected_version is None or rank >= {"hard": 3, "moderate": 2, "easy": 1}[selected_version["difficulty"]]:
                    selected_version = candidate  # Latest version wins ties.

            pivot_due = _should_start_new_idea(
                round_index=round_index,
                next_action=judge_result.get("next_action"),
            )
            if pivot_due and round_index < MAX_VERIFICATION_ROUNDS and new_idea_callback is not None:
                pivot_brief = str(judge_result.get("new_idea_brief") or "").strip()
                if not pivot_brief:
                    pivot_brief = (
                        "Current shortcomings:\n"
                        f"{judge_result.get('summary', '')}\n"
                        f"{judge_result.get('revision_brief', '')}\n"
                        "Avoid in the next idea:\n"
                        "Do not repeat the shortcomings identified above. Choose a new concept "
                        "independently within the sampled category and subcategory."
                    )
                safe_progress({
                    "stage": f"I/round-{round_index}/judge", "state": "pivot_recommended",
                    "message": f"Judge recommends a new Stage B idea after round {round_index}",
                })
                from_idea_id = idea_id_getter() if idea_id_getter else "idea-01"
                replacement_stage_h = Path(new_idea_callback(round_index, pivot_brief, working_package)).resolve()
                replacement_status = _read_json(replacement_stage_h / "status.json")
                if replacement_status.get("status") not in {"implementation_useable", "implementation_verified"}:
                    raise ValueError("Stage B-H pivot did not produce a Stage H package that passed final verification")
                shutil.rmtree(working_i)
                shutil.copytree(replacement_stage_h, working_i, symlinks=True, ignore=shutil.ignore_patterns("verification", "stage-i"))
                working_package = working_i / "task-package"
                package_manifest = _read_json(working_package / "manifest.json")
                task_id = package_manifest.get("task_id", "task")
                domain = f"{package_manifest.get('category', '')}/{package_manifest.get('subcategory', '')}"
                calibration_version = package_manifest.get("calibration_version", calibration_version)
                anchor_metadata_path = working_package / "workspace" / "anchors" / "metadata.json"
                anchor_metadata = _read_json(anchor_metadata_path) if anchor_metadata_path.exists() else {"anchors": []}
                report["concept_pivots"].append({
                    "after_round": round_index,
                    "from_idea_id": from_idea_id,
                    "feedback": pivot_brief,
                    "trigger": "judge_recommended",
                    "stage_h_output": str(replacement_stage_h),
                    "task_id": task_id,
                    "to_idea_id": idea_id_getter() if idea_id_getter else "idea-01",
                })
                round_record["new_idea_started"] = True
                round_record["routing_reason"] = report["concept_pivots"][-1]["trigger"]
                if local_round_index < max_rounds:
                    _wait_before_next_round(round_index, safe_progress)
                continue

            if _accept_verifiable_round_without_revision(
                verifiable=verifiable,
                solved_count=solved_count,
                judge_response_warnings=judge_response_warnings,
            ):
                final_disposition = "accepted_hard" if difficulty == "hard" else "accepted_moderate"
                selected_version = candidate_versions[-1]
                break

            if round_index >= MAX_VERIFICATION_ROUNDS:
                if selected_version is not None:
                    final_disposition = "retained_best_verifiable"
                    report["retention_note"] = "Four rounds ended before a verifiable non-easy task was accepted; retained the hardest verifiable version, including easy if no harder version qualified."
                else:
                    final_disposition = "discarded_unverifiable"
                    report["discard_reason"] = "No round produced a complete, verifiable task package."
                break

            revision_dir = round_dir / "revision-workspace"
            revision_dir.mkdir()
            baseline_dir = round_dir / "revision-before"
            baseline_dir.mkdir()
            shutil.copytree(working_package, baseline_dir / "package", symlinks=True)
            shutil.copytree(judge_workspace, baseline_dir / "judge-experiments", symlinks=True)
            (baseline_dir / "trials").mkdir()
            for trial_index in range(1, SOLVER_TRIALS_PER_ROUND + 1):
                shutil.copytree(round_dir / f"trial-{trial_index}", baseline_dir / "trials" / f"trial-{trial_index}", symlinks=True)
            _write_json(baseline_dir / "judge-report.json", reviser_judge_report)
            shutil.copy2(verification_path, baseline_dir / "stage-i-verification.json")
            revision_package = revision_dir / "package"
            shutil.copytree(working_package, revision_package, symlinks=True)
            reviser_output = round_dir / "reviser_trajectories"
            package_verification_mount = reviser_output / "package-verification"
            package_verification_mount.mkdir(parents=True, exist_ok=True)
            repair_lineage = revision_dir / "lineage-memory.json"
            _write_json(repair_lineage, {"lineage_entries": lineage_entries})
            original_package_manifest = _read_json(working_package / "manifest.json")
            repair_log = revision_dir / "verification" / f"round_{round_index}" / "repair_log.json"
            repair_log_relative = repair_log.relative_to(revision_dir).as_posix()
            revision_goals = []
            if not verifiable:
                revision_goals.append("fix_verifiability")
            if solved_count >= MIN_SOLVED_TRIALS_FOR_HARDENING:
                revision_goals.append("increase_difficulty")
            revision_prompt = _replace(_prompt("stage_i_repair.md"), {
                "TASK_PROMPT": evidence["task_prompt"],
                "RUBRIC": json.dumps(evidence["rubric"], ensure_ascii=False),
                "JUDGE_REPORT": json.dumps(_compact(reviser_judge_report), ensure_ascii=False),
                "CALIBRATION_PLAYBOOK": load_generator_playbook() if calibration_version is not None else "",
                "CALIBRATION_FAILURES": json.dumps(
                    {"summary": calibration_report.summary,
                     "failed_check_ids": calibration_report.failed_check_ids,
                     "failed_checks": [item.to_dict() for item in calibration_report.checks if not item.passed]},
                    ensure_ascii=False,
                ),
                "JUDGE_RESPONSE_NOTES": json.dumps(judge_response_warnings, ensure_ascii=False),
                "DETERMINISTIC_TRIAL_RESULTS": json.dumps({
                    "solved_trial_count": solved_count,
                    "rubric_pass_count": rubric_pass_count,
                    "trial_count": SOLVER_TRIALS_PER_ROUND,
                    "difficulty": observed_difficulty,
                }, ensure_ascii=False),
                "ROUND_INDEX": str(round_index),
                "REPAIR_LOG_FILE": f"/workspace/{repair_log_relative}",
            })
            revision_sandbox = DockerSandbox(
                image_tag, image_archive, revision_dir, round_dir / "revision-sandbox", sandbox_policy,
                read_only_mounts=[
                    (baseline_dir, "/workspace/before"),
                    (package_verification_mount, "/workspace/.taskforge-verification"),
                ],
            )
            reviser_time_limit_note = (
                "no overall time cap"
                if REPAIR_TIMEOUT_SECONDS is None
                else f"up to {REPAIR_TIMEOUT_SECONDS // 60} minutes"
            )
            safe_progress({"stage": f"I/round-{round_index}/reviser", "state": "started",
                           "message": f"round {round_index}/{MAX_VERIFICATION_ROUNDS}: reviser addressing {', '.join(revision_goals) or 'judge findings'}; {reviser_time_limit_note} and ${repair_cost_limit:.2f}"})
            repair_result = RefinementRepairAgent(
                reviser_output, revision_sandbox, max_cost_usd=repair_cost_limit, operator_category=package_manifest.get("category"),
                timeout_seconds=REPAIR_TIMEOUT_SECONDS, experience_memory_path=experience_memory_path,
                progress=scoped_progress(round_index, "reviser"),
            ).run(revision_prompt)
            reviser_cost = repair_result.get("estimated_glm_cost_usd")
            if isinstance(reviser_cost, (int, float)) and reviser_cost >= 0:
                glm_reviser_spend_usd += float(reviser_cost)
            _write_json(round_dir / "reviser-result.json", repair_result)
            after_dir = round_dir / "revision-after"
            after_dir.mkdir()
            shutil.copytree(revision_package, after_dir / "package", symlinks=True)
            shutil.copytree(baseline_dir / "judge-experiments", after_dir / "judge-experiments", symlinks=True)
            shutil.copytree(baseline_dir / "trials", after_dir / "trials", symlinks=True)
            shutil.copy2(baseline_dir / "stage-i-verification.json", after_dir / "stage-i-verification.json")
            shutil.copy2(round_dir / "judge-report.json", after_dir / "judge-report.json")
            shutil.copy2(round_dir / "reviser-result.json", after_dir / "reviser-result.json")
            diff_dir = round_dir / "revision-diff"
            changed_files = _write_workspace_diff(baseline_dir, after_dir, diff_dir)
            round_record["revision"] = {
                "result": str(round_dir / "reviser-result.json"),
                "transcript": repair_result.get("transcript"),
                "before_snapshot": str(baseline_dir), "after_snapshot": str(after_dir),
                "diff_json": str(diff_dir / "workspace-diff.json"),
                "diff_patch": str(diff_dir / "workspace-diff.patch"), "changed_files": changed_files,
                "goals": revision_goals,
            }
            if any(event.get("exhausted") for event in repair_result.get("glm_upstream_retry_events", [])):
                raise RuntimeError("Stage I reviser exhausted upstream or proxy recovery retries; the round is infrastructure-incomplete")
            if repair_result.get("agent_status") != "completed":
                raise RuntimeError(repair_result.get("error") or "Stage I reviser failed")
            if repair_result.get("status") not in {"accepted", "updated", "discarded"}:
                raise ValueError("Stage I reviser returned an invalid revision status")
            if not repair_log.is_file():
                raise ValueError("Stage I reviser did not write its required repair_log.json")
            repair_log_data = _read_json(repair_log)
            if repair_log_data.get("status") != repair_result.get("status"):
                raise ValueError("Stage I reviser response status does not match repair_log.json")
            unsafe_symlinks = [
                path for path in revision_dir.rglob("*")
                if path.is_symlink()
                and not path.relative_to(revision_dir).as_posix().startswith("package/workspace/repository/")
            ]
            if unsafe_symlinks:
                raise RuntimeError("Stage I reviser created a symlink in its workspace; revision rejected")
            revised_repository = revision_dir / "package" / "workspace" / "repository"
            if revised_repository.exists():
                repository_tree_manifest(revised_repository)
            lineage_update = _read_json(repair_lineage)
            updated_lineage = lineage_update.get("lineage_entries") if isinstance(lineage_update, dict) else None
            if not isinstance(updated_lineage, list) or any(not isinstance(item, dict) for item in updated_lineage):
                raise ValueError("Stage I reviser lineage-memory.json must contain a lineage_entries array of objects")
            lineage_entries = updated_lineage
            prompt_path = revision_package / "workspace" / "task" / "task_prompt.md"
            rubric_path = revision_package / "authoring" / "rubric.json"
            if not prompt_path.is_file():
                raise ValueError("Stage I revision removed required workspace/task/task_prompt.md")
            _validate_rubric(_read_json(rubric_path))
            synthetic_root = revision_package / "workspace" / "synthetic"
            manifest_path = synthetic_root / "manifest.json"
            if not manifest_path.is_file():
                raise ValueError("Stage I revision removed required synthetic/manifest.json")
            manifest = _read_json(manifest_path)
            synthetic_hashes = {
                path.relative_to(synthetic_root).as_posix(): _sha(path)
                for path in sorted(synthetic_root.rglob("*")) if path.is_file() and path != manifest_path
            }
            if not isinstance(manifest, dict) or set(manifest) != {"version", "files"} or manifest.get("version") != 1:
                raise ValueError("Stage I revision synthetic manifest must use the version 1 schema")
            manifest["files"] = [{"path": name, "sha256": digest} for name, digest in synthetic_hashes.items()]
            _write_json(manifest_path, manifest)
            from infra.stage_h_dependencies import apply_reviser_solver_requests
            revised_environment = apply_reviser_solver_requests(
                original_package_manifest.get("environment_plan"), reviser_output
            )
            if revised_environment is not None:
                if "environment_plan" not in original_package_manifest:
                    original_package_manifest["legacy_dependency_inference"] = True
                original_package_manifest["environment_plan"] = revised_environment
            _refresh_package_manifest(revision_package, original_package_manifest)
            if repair_result["status"] == "discarded":
                safe_progress({"stage": "I/reviser", "state": "discarded",
                               "message": "Reviser marked the task unrepairable; using the best earlier verifiable version if available"})
                if selected_version is not None:
                    final_disposition = "retained_best_verifiable"
                else:
                    final_disposition = "discarded_unverifiable"
                break
            if repair_result["status"] == "accepted":
                safe_progress({"stage": "I/reviser", "state": "accepted",
                               "message": "Reviser found no justified changes; stopping with the best verifiable version"})
                if selected_version is not None:
                    final_disposition = "retained_best_verifiable"
                else:
                    final_disposition = "discarded_unverifiable"
                break

            shutil.rmtree(working_package)
            shutil.copytree(revision_package, working_package, symlinks=True)
            task_id = _read_json(working_package / "manifest.json")["task_id"]
            anchor_metadata_path = working_package / "workspace" / "anchors" / "metadata.json"
            anchor_metadata = _read_json(anchor_metadata_path) if anchor_metadata_path.exists() else {"anchors": []}
            revision_count += 1
            safe_progress({"stage": "I/reviser", "state": "updated",
                           "message": f"Revised package saved; preparing fresh three-trial round {round_index + 1}"})
            if local_round_index < max_rounds:
                _wait_before_next_round(round_index, safe_progress)

        if final_disposition is None:
            if selected_version is not None:
                final_disposition = "retained_best_verifiable"
            else:
                final_disposition = "discarded_unverifiable"
        if selected_version is not None:
            selected_package = Path(selected_version["package"])
            shutil.rmtree(working_package)
            shutil.copytree(selected_package, working_package, symlinks=True)
            anchor_metadata_path = working_package / "workspace" / "anchors" / "metadata.json"
            anchor_metadata = _read_json(anchor_metadata_path) if anchor_metadata_path.exists() else {"anchors": []}
            report["selected_round"] = selected_version["round"]
            report["difficulty"] = selected_version["difficulty"]
            report["solved_trial_count"] = selected_version["solved_trial_count"]
            report["rubric_pass_count"] = selected_version["rubric_pass_count"]
            report["selected_task_package"] = str(working_package.resolve())
            report["stage_h_output"] = selected_version.get("stage_h_output", str(working_i.resolve()))
            report["selected_idea_id"] = selected_version.get("idea_id", "idea-01")
        else:
            report["selected_round"] = None
            report["difficulty"] = None
            report["solved_trial_count"] = None
            report["stage_h_output"] = str(working_i.resolve())
            report["selected_idea_id"] = None
        report["status"] = final_disposition
        report["accepted"] = selected_version is not None
        report["benchmark_retained"] = selected_version is not None
        report["glm_solved"] = bool(selected_version and selected_version["solved_trial_count"] > 0)
        report["glm_submitted"] = any(
            trial.get("submission_mode") == "finish"
            for round_record in report["rounds"] for trial in round_record.get("trials", [])
        )
        report["workspace_snapshot_graded_trial_count"] = sum(
            trial.get("submission_mode") == "workspace_snapshot"
            for round_record in report["rounds"] for trial in round_record.get("trials", [])
        )
        report["workspace_snapshot_passed_trial_count"] = sum(
            trial.get("submission_mode") == "workspace_snapshot" and trial.get("rubric_pass")
            for round_record in report["rounds"] for trial in round_record.get("trials", [])
        )
        report["glm_trial_cost_limit_usd"] = trial_cost_limit
        report["glm_solver_max_total_cost_usd"] = trial_cost_limit * SOLVER_TRIALS_PER_ROUND * max_rounds
        report["estimated_glm_solver_cost_usd"] = glm_solver_spend_usd
        report["glm_judge_cost_limit_per_round_usd"] = judge_cost_limit
        report["glm_judge_max_total_cost_usd"] = judge_cost_limit * max_rounds
        report["estimated_glm_judge_cost_usd"] = glm_judge_spend_usd
        report["glm_reviser_cost_limit_per_revision_usd"] = repair_cost_limit
        report["glm_reviser_max_total_cost_usd"] = repair_cost_limit * (max_rounds - 1)
        report["estimated_glm_reviser_cost_usd"] = glm_reviser_spend_usd
        report["glm_max_total_cost_usd"] = (
            report["glm_solver_max_total_cost_usd"] + report["glm_judge_max_total_cost_usd"]
            + report["glm_reviser_max_total_cost_usd"]
        )
        report["estimated_glm_total_cost_usd"] = glm_solver_spend_usd + glm_judge_spend_usd + glm_reviser_spend_usd
        report["solver_timeout_seconds_per_trial"] = SOLVER_TIMEOUT_SECONDS
        report["solver_time_remaining_tool"] = "time_remaining returns elapsed/remaining wall-clock seconds from the attempt's monotonic deadline"
        report["timeout_workspace_grading_policy"] = {
            "enabled": True,
            "when": "no accepted finish submission",
            "scope": "complete final solver workspace snapshot",
            "counts_as_solved_if": "deterministic grader passes and every rubric item is satisfied",
        }
        report["solver_trial_execution"] = "concurrent, isolated workspace per trial"
        report["initial_stage_i_wait_seconds"] = max(0, int(initial_wait_seconds))
        report["between_round_wait_seconds"] = ROUND_TRANSITION_WAIT_SECONDS
        report["solver_trial_rate_limit_retry_policy"] = {
            "upstream_status": 429, "max_retries": 5, "backoff_seconds": [10, 30, 60, 300, 600],
            "jitter": "none; honor a longer provider Retry-After value",
            "exhausted_trial_counts_as_solver_miss": False,
        }
        report["upstream_server_error_retry_policy"] = {
            "max_retries": 5, "backoff_seconds": [10, 30, 60, 300, 600],
            "applies_to": "upstream HTTP 500, 502, 503, 504 and Z.ai code 1234 responses",
        }
        report["missing_usage_policy"] = {
            "assumed_cost_usd_per_completed_response": 0.005,
            "wait_before_next_model_request_seconds": 300,
            "pause_agent_timers_during_wait": True,
        }
        report["proxy_recovery_policy"] = {
            "transient_transport_errors": {"max_retries": 5, "backoff_seconds": [10, 30, 60, 300, 600]},
            "lost_response": {"action": "replay the same model request", "max_retries": 5, "backoff_seconds": [10, 30, 60, 300, 600]},
            "malformed_request": {"action": "discard request and restart the agent with a fresh request", "max_restarts": 5},
            "recovery_limit": "at most five malformed, lost-response, and transient-transport recoveries combined per agent",
        }
        report["revision_rounds_used"] = revision_count
        report["completed_at_utc"] = datetime.now(timezone.utc).isoformat()
        lineage_entries.append({
            "task_id": task_id, "outcome": final_disposition, "difficulty": report["difficulty"],
            "anchors": anchor_metadata.get("anchors", []), "stage_i_output": str(output_dir),
        })
        _write_json(lineage_memory, {"lineage_entries": lineage_entries})
        _write_json(output_dir / "report.json", report)
        _write_json(output_dir / "status.json", {
            "status": final_disposition, "difficulty": report["difficulty"],
            "glm_solved": report["glm_solved"], "benchmark_retained": report["benchmark_retained"],
            "report": str((output_dir / "report.json").resolve()),
        })
        safe_progress({"stage": "I", "state": "completed",
                       "message": f"final status={final_disposition}; difficulty={report['difficulty']}; retained={report['benchmark_retained']}",
                       "artifact": str(output_dir / "report.json")})
        return output_dir / "report.json"
    except Exception as exc:
        if isinstance(exc, InfrastructureError):
            report["status"] = "infrastructure_error"
            report["infrastructure_error"] = exc.diagnostic
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["estimated_glm_solver_cost_usd"] = glm_solver_spend_usd
        report["estimated_glm_judge_cost_usd"] = glm_judge_spend_usd
        report["estimated_glm_reviser_cost_usd"] = glm_reviser_spend_usd
        report["estimated_glm_total_cost_usd"] = glm_solver_spend_usd + glm_judge_spend_usd + glm_reviser_spend_usd
        report["completed_at_utc"] = datetime.now(timezone.utc).isoformat()
        _write_json(output_dir / "report.json", report)
        _write_json(output_dir / "status.json", {
            "status": report["status"], "error": report["error"],
            "report": str((output_dir / "report.json").resolve()),
        })
        if not any(isinstance(item, dict) and item.get("stage_i_output") == str(output_dir) for item in lineage_entries):
            lineage_entries.append({"task_id": task_id, "outcome": "infrastructure_error" if isinstance(exc, InfrastructureError) else "failed", "anchors": anchor_metadata.get("anchors", []),
                                    "stage_i_output": str(output_dir), "error": report["error"]})
            _write_json(lineage_memory, {"lineage_entries": lineage_entries})
        raise
