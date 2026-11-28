"""Stage J: solve, score, reflect, attribute, and repair a verified task package."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
import difflib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .glm_adapter import DockerSolverSandbox, GLMToolAgent
from .claude_code_solver import ClaudeCodeSolverAgent
from .package_verification import grade_stage_j_submission, run_package_verification
from .stage_j_repair_agent import StageJRepairAgent
from .stage_i_claude import ROLE_DIRS

CLAUDE_MODEL = "claude-sonnet-5-5"
MAX_VERIFICATION_ROUNDS = 4
DEFAULT_GLM_SOFT_TARGET_USD = 1.75
DEFAULT_GLM_HARD_LIMIT_USD = 1.75
MAX_GLM_ATTEMPT_COST_USD = 1.75
SOLVER_TIMEOUT_SECONDS = 60 * 60
REPAIR_TIMEOUT_SECONDS = 30 * 60
DEFAULT_REPAIR_COST_USD = 0.75


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _json_from_text(text: str) -> Any:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start:end + 1])
        raise


def _anthropic() -> Any:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise RuntimeError("set ANTHROPIC_API_KEY before running Stage J Claude roles")
    try:
        from anthropic import Anthropic
    except ImportError as exc:
        raise RuntimeError("install the Anthropic SDK with: python -m pip install -e '.[stage-b]'") from exc
    return Anthropic()


def _prompt(name: str) -> str:
    path = Path(__file__).resolve().parents[1] / "prompts" / name
    return path.read_text(encoding="utf-8")


def _claude_json(client: Any, prompt: str, *, max_tokens: int = 16000) -> Any:
    response = client.messages.create(
        model=CLAUDE_MODEL, max_tokens=max_tokens,
        system="Follow the supplied role exactly. Return only valid JSON.",
        messages=[{"role": "user", "content": prompt}],
    )
    text = "\n".join(getattr(block, "text", "") for block in response.content if getattr(block, "type", "") == "text")
    return _json_from_text(text)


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
            raise ValueError("Stage J requires workspace/task/task_prompt.md in the Stage I task package")
    rubric_path = package / "authoring" / "rubric.json"
    rubric = _read_json(rubric_path)
    _validate_rubric(rubric)
    synthetic_root = package / "workspace" / "synthetic"
    manifest_path = synthetic_root / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError("Stage J requires workspace/synthetic/manifest.json")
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
            workspace_files.append({"path": relative, "content": "[binary or unsupported format; path is available to the solver but Stage J did not parse its contents]"})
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
    shutil.copytree(package, root / "package")
    if solver_dir.is_dir():
        shutil.copytree(solver_dir, root / "solver-evidence")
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
    """Rebuild TaskForge's role-file inventory and hashes after an editable repair."""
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
                "purpose": old.get("purpose", "Added or updated during Stage J package repair."),
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            })
    manifest = dict(original_manifest)
    manifest["files"] = entries
    _write_json(package / "manifest.json", manifest)


def _validate_score(report: Any, rubric: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(report, dict) or not isinstance(report.get("rubric_scores"), list):
        raise ValueError("Stage J score report must contain rubric_scores array")
    scores = report["rubric_scores"]
    if len(scores) != len(rubric):
        raise ValueError("Stage J score report must contain exactly one result per rubric item")
    for index, (entry, item) in enumerate(zip(scores, rubric)):
        if entry.get("rubric_item_index") != index or entry.get("score") != item["score"] or entry.get("criterion") != item["criterion"]:
            raise ValueError(f"Stage J score report did not echo rubric item {index} correctly")
        award = entry.get("awarded_score")
        if not isinstance(award, int) or isinstance(award, bool):
            raise ValueError(f"Stage J award for item {index} must be an integer")
        if item["score"] > 0 and not 0 <= award <= item["score"]:
            raise ValueError(f"Stage J award for positive item {index} is out of range")
        if item["score"] < 0 and not item["score"] <= award <= 0:
            raise ValueError(f"Stage J penalty award for item {index} is out of range")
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
        raise RuntimeError(f"Stage J package grader did not complete: {grader_run.get('grader_protocol_error') or grader_run.get('error') or 'invalid grader result'}")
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
        "scoring_method": "stage_i_package_grader",
        "grader_passed": grader_result["passed"],
        "grader_checks": checks,
        "rubric_mapping_mode": "per_item" if fully_mapped else "overall_grader_verdict",
        "rubric_scores": scores,
        "rationale": "Scores are derived deterministically from the Stage I package grader; no language model assigned or changed rubric points.",
    }
    _validate_score(scoring, rubric)
    return scoring


def _validate_rubric(rubric: Any) -> None:
    if not isinstance(rubric, list) or not rubric:
        raise ValueError("Stage J repair must leave a non-empty ordered rubric array")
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


def _validate_attribution(result: Any, findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(result, dict) or not isinstance(result.get("attributions"), list):
        raise ValueError("Stage J attribution response must contain an attributions array")
    entries = result["attributions"]
    if len(entries) != len(findings):
        raise ValueError("Stage J attribution must return one judgment for every finding")
    allowed = {"Agent", "Rubric", "Task"}
    for index, (entry, finding) in enumerate(zip(entries, findings)):
        if not isinstance(entry, dict) or entry.get("finding_id") != finding["finding_id"]:
            raise ValueError(f"Stage J attribution entry {index} must preserve its finding_id")
        if entry.get("score") != finding.get("score") or entry.get("awarded_score") != finding.get("awarded_score"):
            raise ValueError(f"Stage J attribution entry {index} changed its score")
        labels = entry.get("labels")
        if not isinstance(labels, list) or not labels or any(label not in allowed for label in labels):
            raise ValueError(f"Stage J attribution entry {index} has invalid cause labels")
        if labels != [label for label in ("Agent", "Rubric", "Task") if label in labels]:
            raise ValueError(f"Stage J attribution entry {index} labels must be in canonical order")
        if entry.get("primary_cause") not in labels:
            raise ValueError(f"Stage J attribution entry {index} primary_cause must be one of its labels")
    return entries


def run_stage_j(stage_i_output: Path, output_dir: Path | None = None, lineage_memory: Path | None = None,
                progress: Callable[[dict[str, Any]], None] | None = None) -> Path:
    """Execute one task through at most four solve/score/reflect/attribute rounds."""
    stage_i_output = stage_i_output.resolve()
    output_dir = (output_dir or stage_i_output / "stage-j").resolve()
    if output_dir.exists():
        raise FileExistsError(f"Stage J output already exists: {output_dir}")
    package = stage_i_output / "task-package"
    status = _read_json(stage_i_output / "status.json")
    if status.get("status") != "implementation_verified":
        raise ValueError("Stage J requires a Stage I package that passed final verification")
    output_dir.mkdir(parents=True)
    client = _anthropic()
    report: dict[str, Any] = {"stage": "J", "started_at_utc": datetime.now(timezone.utc).isoformat(),
                              "stage_i_output": str(stage_i_output), "status": "failed", "rounds": [],
                              "stage_i_validation_passed": status.get("stage_i_validation_passed", True),
                              "stage_i_validation_errors": status.get("stage_i_validation_errors", [])}
    working_i = output_dir / "working-stage-i"
    shutil.copytree(stage_i_output, working_i, ignore=shutil.ignore_patterns("verification", "stage-j"))
    working_package = working_i / "task-package"
    lineage_memory = (lineage_memory or output_dir / "lineage-memory.json").resolve()
    lineage_memory.parent.mkdir(parents=True, exist_ok=True)
    existing_lineage = _read_json(lineage_memory) if lineage_memory.exists() else {"lineage_entries": []}
    lineage_entries = list(existing_lineage.get("lineage_entries", []))
    anchor_metadata_path = working_package / "workspace" / "anchors" / "metadata.json"
    anchor_metadata = _read_json(anchor_metadata_path) if anchor_metadata_path.exists() else {"anchors": []}
    task_id = _read_json(working_package / "manifest.json").get("task_id", "task")
    final_disposition = "discarded"
    glm_spend_usd = 0.0
    repair_glm_spend_usd = 0.0
    repair_round = 0
    last_rubric_pass = False
    last_repairable_count = 0
    try:
        while True:
            round_dir = output_dir / f"round-{repair_round + 1}"
            round_dir.mkdir()
            deliverable_dir = working_package / "workspace" / "deliverable"
            if deliverable_dir.exists():
                shutil.rmtree(deliverable_dir)
            deliverable_dir.mkdir(parents=True)
            if progress:
                progress({"stage": "J", "state": "started", "message": f"Stage J verification round {repair_round + 1} is starting"})
            j_report_path = run_package_verification(working_i, round_dir / "verification", progress=progress,
                                                    require_verified_status=True)
            j_report = _read_json(j_report_path)
            if not j_report.get("image_export", {}).get("archive"):
                raise RuntimeError(f"Stage J verification did not export a runnable image: {j_report.get('summary', j_report.get('error'))}")
            evidence = _package_evidence(working_package)
            workspace = working_package / "workspace"
            solver_tool_list = "- code_exec(cmd): run a shell command in /workspace (10-minute command limit).\n- finish(summary, files): submit existing absolute paths under /workspace/deliverable/.\n- abandon(reason): report a truly blocking missing input or incoherent task."
            refs = "\n".join(f"- /workspace/{x['path']}" for x in evidence["workspace_files"] if x["path"] != "task/task_prompt.md")
            if not refs:
                refs = "- No additional solver-visible reference files."
            solver_prompt = _replace(_prompt("stage_j_solver.md"), {
                "REFERENCE_FILES": refs, "SOLVER_TOOLS": solver_tool_list, "TASK_PROMPT": evidence["task_prompt"]
            })
            sandbox = DockerSolverSandbox(j_report["image_build"]["runtime_image"]["tag"],
                Path(j_report["image_export"]["archive"]), workspace, round_dir / "glm", j_report.get("sandbox_policy", {}))
            target_usd = float(os.environ.get("GLM_STAGE_J_TARGET_COST_USD", DEFAULT_GLM_SOFT_TARGET_USD))
            hard_limit_usd = float(os.environ.get("GLM_STAGE_J_MAX_COST_USD", DEFAULT_GLM_HARD_LIMIT_USD))
            if target_usd <= 0 or hard_limit_usd < target_usd or hard_limit_usd > MAX_GLM_ATTEMPT_COST_USD:
                raise ValueError("Stage J GLM hard cost limit must be at least the positive target and no more than $1.75 per solve attempt")
            remaining_budget_usd = hard_limit_usd
            solver_provider = os.environ.get("TASKFORGE_STAGE_J_SOLVER", "claude-code-glm").strip().lower()
            if progress:
                progress({"stage": "J/GLM", "state": "started", "message": f"GLM solve started; up to 1 hour for round {repair_round + 1}; up to ${remaining_budget_usd:.2f} GLM budget for this solve attempt"})
            if solver_provider == "glm":
                glm = GLMToolAgent(
                    round_dir / "glm", sandbox, timeout_seconds=SOLVER_TIMEOUT_SECONDS,
                    max_cost_usd=remaining_budget_usd, max_api_turns=None, progress=progress,
                ).run(
                    "You are an independent coding task solver. Follow the task and use only solver-visible files/tools.", solver_prompt)
            elif solver_provider == "claude-code-glm":
                glm = ClaudeCodeSolverAgent(
                    round_dir / "glm", sandbox, timeout_seconds=SOLVER_TIMEOUT_SECONDS,
                    max_budget_usd=remaining_budget_usd, max_turns=None, progress=progress,
                ).run("You are an independent coding task solver. Follow the task and use only solver-visible files/tools.", solver_prompt)
            else:
                raise ValueError("TASKFORGE_STAGE_J_SOLVER must be 'claude-code-glm' or 'glm'")
            request_cost = glm.get("estimated_glm_cost_usd")
            if isinstance(request_cost, (int, float)) and request_cost >= 0:
                glm_spend_usd += float(request_cost)
            glm["estimated_cumulative_glm_cost_usd"] = glm_spend_usd
            glm["glm_cost_target_usd"] = target_usd
            glm["glm_hard_cost_limit_usd"] = hard_limit_usd
            glm["glm_cost_budget_scope"] = "per_solver_attempt; reset after repair"
            _write_json(round_dir / "glm" / "result.json", glm)
            if progress:
                progress({"stage": "J/GLM", "state": "completed" if glm["status"] == "solved" else "failed",
                          "message": f"GLM status={glm['status']}; elapsed {glm.get('elapsed_seconds', 0):.1f}s; {glm.get('tool_calls', 0)} tool calls",
                          "artifact": str(round_dir / "glm" / "result.json")})
            if glm["status"] != "solved":
                last_rubric_pass = False
                report["rounds"].append({"round": repair_round + 1, "stage_j": str(j_report_path), "glm": glm})
                final_disposition = "unsolved"
                break
            deliverable_files = []
            for path in glm["finish"]["files"]:
                p = Path(path)
                raw = p.read_bytes()
                relative = str(p.relative_to(workspace))
                try:
                    content = raw.decode("utf-8")
                except UnicodeDecodeError:
                    content = f"[binary deliverable; {len(raw)} bytes; sha256={hashlib.sha256(raw).hexdigest()}; text-based reflection cannot parse this format]"
                deliverable_files.append({"path": relative, "content": content[:60_000]})
            grader_run = grade_stage_j_submission(
                working_i, workspace, glm["finish"]["files"], round_dir / "grader"
            )
            if progress:
                progress({"stage": "J/score", "state": "completed" if grader_run.get("status") == "completed" else "failed",
                          "message": "Stage I package grader evaluated the solver submission",
                          "artifact": str(round_dir / "grader" / "result.json")})
            scoring = _score_with_package_grader(grader_run, evidence["rubric"])
            scores = _validate_score(scoring, evidence["rubric"])
            last_rubric_pass = bool(scoring["grader_passed"] and all(item["satisfied"] for item in scores))
            _write_json(round_dir / "scoring.json", scoring)
            failures = [{"finding_id": f"score-{i}", "rubric_item_index": i, "criterion": x["criterion"],
                         "score": x["score"], "awarded_score": x["awarded_score"], "rationale": x["rationale"]}
                        for i, x in enumerate(scores) if not x["satisfied"]]
            if all(item["satisfied"] for item in scores):
                reflector_prompt = _replace(_prompt("stage_j_reflector.md"), {
                    "TASK_PROMPT": evidence["task_prompt"], "REFERENCE_FILES_PARSED": json.dumps(evidence["workspace_files"], ensure_ascii=False),
                    "RUBRIC": json.dumps(evidence["rubric"], ensure_ascii=False), "SCORING_REPORT": json.dumps(scoring, ensure_ascii=False),
                    "SOLVER_TRACE": _solver_trace_for_review(round_dir / "glm" / "tool-transcript.json"),
                    "REFERENCE_DELIVERABLE_PARSED": json.dumps(deliverable_files, ensure_ascii=False),
                    "STAGE_J_REPORT": json.dumps(_compact(j_report), ensure_ascii=False),
                    "PRIVATE_PACKAGE_EVIDENCE": json.dumps(evidence["private"], ensure_ascii=False),
                })
                if progress:
                    progress({"stage": "J/reflect", "state": "started", "message": "Claude is auditing the full-credit result for rubric/task loopholes"})
                reflector = _claude_json(client, reflector_prompt)
                if not isinstance(reflector, dict) or not isinstance(reflector.get("flags"), list):
                    raise ValueError("Stage J reflector response must contain a flags array")
            else:
                reflector = {"flags": [], "summary": "Skipped because the GLM deliverable did not receive full rubric credit."}
            if progress:
                progress({"stage": "J/reflect", "state": "completed",
                          "message": f"reflector flagged {len(reflector['flags'])} possible issue(s)" if last_rubric_pass else "skipped: rubric score was not full credit",
                          "artifact": str(round_dir / "reflector.json")})
            for index, flag in enumerate(reflector["flags"]):
                if not isinstance(flag, dict) or not isinstance(flag.get("finding_id"), str) or not flag["finding_id"].strip():
                    raise ValueError(f"Stage J reflector flag {index} needs a finding_id")
                rubric_index = flag.get("rubric_item_index")
                if rubric_index is None:
                    if flag.get("score") is not None or flag.get("awarded_score") is not None:
                        raise ValueError("reflector flags without rubric coverage must use null score fields")
                elif not isinstance(rubric_index, int) or isinstance(rubric_index, bool) or not 0 <= rubric_index < len(scores):
                    raise ValueError(f"Stage J reflector flag {index} has an invalid rubric_item_index")
                elif flag.get("score") != scores[rubric_index]["score"] or flag.get("awarded_score") != scores[rubric_index]["awarded_score"]:
                    raise ValueError(f"Stage J reflector flag {index} changed its rubric scores")
                if not isinstance(flag.get("evidence"), list) or not flag["evidence"]:
                    raise ValueError(f"Stage J reflector flag {index} needs evidence")
            _write_json(round_dir / "reflector.json", reflector)
            findings = failures + [{"finding_id": x.get("finding_id", f"reflector-{i+1}"),
                          "rubric_item_index": x.get("rubric_item_index"), "criterion": x.get("criterion"),
                          "score": x.get("score"), "awarded_score": x.get("awarded_score"), "rationale": x.get("concern"),
                          "evidence": x.get("evidence")} for i, x in enumerate(reflector["flags"])]
            if not findings:
                final_disposition = "accepted"
                report["rounds"].append({"round": repair_round + 1, "stage_j": str(j_report_path), "glm": glm,
                    "grader": str(round_dir / "grader" / "result.json"), "scoring": str(round_dir / "scoring.json"),
                    "reflector": str(round_dir / "reflector.json"), "findings": []})
                break
            attribution_prompt = _replace(_prompt("stage_j_attribution.md"), {
                "TASK_PROMPT": evidence["task_prompt"], "REFERENCE_FILES_PARSED": json.dumps(evidence["workspace_files"], ensure_ascii=False),
                "REFERENCE_DELIVERABLE_PARSED": json.dumps(deliverable_files, ensure_ascii=False),
                "RUBRIC": json.dumps(evidence["rubric"], ensure_ascii=False), "FINDINGS": json.dumps(findings, ensure_ascii=False),
                "SOLVER_TRACE": _solver_trace_for_review(round_dir / "glm" / "tool-transcript.json"),
                "STAGE_J_REPORT": json.dumps(_compact(j_report), ensure_ascii=False), "ROUND_INDEX": str(repair_round + 1),
            })
            if progress:
                progress({"stage": "J/attribute", "state": "started", "message": f"Claude is attributing {len(findings)} score/reflector finding(s)"})
            attribution = _claude_json(client, attribution_prompt)
            entries = _validate_attribution(attribution, findings)
            _write_json(round_dir / "attribution.json", attribution)
            repairable = [x for x in entries if any(label in x.get("labels", []) for label in ("Rubric", "Task"))]
            last_repairable_count = len(repairable)
            if progress:
                progress({"stage": "J/attribute", "state": "completed",
                          "message": f"{len(repairable)} finding(s) have a Rubric or Task label",
                          "artifact": str(round_dir / "attribution.json")})
            report["rounds"].append({"round": repair_round + 1, "stage_j": str(j_report_path), "glm": glm,
                "grader": str(round_dir / "grader" / "result.json"),
                "scoring": str(round_dir / "scoring.json"), "reflector": str(round_dir / "reflector.json"),
                "attribution": str(round_dir / "attribution.json"), "finding_count": len(findings),
                "repairable_count": len(repairable)})
            if not repairable:
                final_disposition = "accepted_with_agent_failures"
                break
            if repair_round + 1 >= MAX_VERIFICATION_ROUNDS:
                final_disposition = "discarded"
                report["discard_reason"] = "Rubric/Task defects remain after four verification rounds"
                break
            scenario_dir = round_dir / "repair-workspace"
            scenario_dir.mkdir()
            baseline_dir = round_dir / "repair-before"
            review_files = {
                "scoring.json": scoring,
                "reflector.json": reflector,
                "attribution.json": attribution,
                "stage-j-verification.json": _compact(j_report),
            }
            _copy_repair_snapshot(baseline_dir, working_package, round_dir / "glm", review_files)
            repair_package = scenario_dir / "package"
            shutil.copytree(working_package, repair_package)
            (scenario_dir / "before").mkdir()
            repair_lineage = scenario_dir / "lineage-memory.json"
            _write_json(repair_lineage, {"lineage_entries": lineage_entries})
            original_package_manifest = _read_json(working_package / "manifest.json")
            anchors_before = baseline_dir / "package" / "workspace" / "anchors"
            anchor_before = {p.relative_to(anchors_before).as_posix(): _sha(p)
                             for p in anchors_before.rglob("*") if p.is_file()} if anchors_before.exists() else {}
            delivered_before = baseline_dir / "package" / "workspace" / "deliverable"
            deliverable_before = {p.relative_to(delivered_before).as_posix(): _sha(p)
                                  for p in delivered_before.rglob("*") if p.is_file()} if delivered_before.exists() else {}
            repair_round_number = repair_round + 1
            repair_log = scenario_dir / "verification" / f"round_{repair_round_number}" / "repair_log.json"
            repair_log_relative = repair_log.relative_to(scenario_dir).as_posix()
            repair_prompt = _replace(_prompt("stage_j_repair.md"), {
                "TASK_PROMPT": evidence["task_prompt"], "REFERENCE_FILES_PARSED": json.dumps(evidence["workspace_files"], ensure_ascii=False),
                "RUBRIC": json.dumps(evidence["rubric"], ensure_ascii=False), "REFERENCE_DELIVERABLE_PARSED": json.dumps(deliverable_files, ensure_ascii=False),
                "ATTRIBUTIONS": json.dumps(attribution, ensure_ascii=False), "STAGE_J_REPORT": json.dumps(_compact(j_report), ensure_ascii=False),
                "ROUND_INDEX": str(repair_round_number), "LINEAGE_MEMORY_FILE": "/workspace/lineage-memory.json",
                "REPAIR_LOG_FILE": f"/workspace/{repair_log_relative}",
            })
            repair_sandbox = DockerSolverSandbox(j_report["image_build"]["runtime_image"]["tag"],
                Path(j_report["image_export"]["archive"]), scenario_dir, round_dir / "repair",
                j_report.get("sandbox_policy", {}), read_only_mounts=[(baseline_dir, "/workspace/before")])
            try:
                repair_cost_limit = float(os.environ.get("GLM_STAGE_J_REPAIR_MAX_COST_USD", DEFAULT_REPAIR_COST_USD))
            except ValueError as exc:
                raise ValueError("GLM_STAGE_J_REPAIR_MAX_COST_USD must be a number") from exc
            if not 0 < repair_cost_limit <= DEFAULT_REPAIR_COST_USD:
                raise ValueError("Stage J repair GLM spend cap must be positive and no more than $0.75 per repair round")
            if progress:
                progress({"stage": "J/repair", "state": "started",
                          "message": f"Claude Code + GLM repair started for round {repair_round_number}; up to 30 minutes and ${repair_cost_limit:.2f}"})
            repair_result = StageJRepairAgent(
                round_dir / "repair", repair_sandbox, max_cost_usd=repair_cost_limit,
                timeout_seconds=REPAIR_TIMEOUT_SECONDS, progress=progress,
            ).run(repair_prompt)
            repair_cost = repair_result.get("estimated_glm_cost_usd")
            if isinstance(repair_cost, (int, float)) and repair_cost >= 0:
                repair_glm_spend_usd += float(repair_cost)
            _write_json(round_dir / "repair-result.json", repair_result)
            # Capture the raw workspace immediately. Even if later validation rejects
            # the repair (or the agent times out), retain an after snapshot and diff.
            after_dir = round_dir / "repair-after"
            after_review_files = {**review_files, "repair-result.json": repair_result}
            _copy_repair_snapshot(after_dir, repair_package, round_dir / "glm", after_review_files)
            diff_dir = round_dir / "repair-diff"
            changed_files = _write_workspace_diff(baseline_dir, after_dir, diff_dir)
            report["rounds"][-1]["repair"] = {
                "result": str(round_dir / "repair-result.json"),
                "transcript": repair_result.get("transcript"),
                "before_snapshot": str(baseline_dir),
                "after_snapshot": str(after_dir),
                "diff_json": str(diff_dir / "workspace-diff.json"),
                "diff_patch": str(diff_dir / "workspace-diff.patch"),
                "changed_files": changed_files,
            }
            if repair_result.get("agent_status") != "completed":
                raise RuntimeError(repair_result.get("error") or "Stage J repair agent failed")
            if repair_result.get("status") not in {"accepted", "updated", "discarded"}:
                raise ValueError("Stage J repair agent returned an invalid repair status")
            if not repair_log.is_file():
                raise ValueError("Stage J repair agent did not write its required repair_log.json")
            repair_log_data = _read_json(repair_log)
            if repair_log_data.get("status") != repair_result.get("status"):
                raise ValueError("Stage J repair response status does not match repair_log.json")
            anchors_after = repair_package / "workspace" / "anchors"
            after_hashes = {p.relative_to(anchors_after).as_posix(): _sha(p)
                            for p in anchors_after.rglob("*") if p.is_file()} if anchors_after.exists() else {}
            if anchor_before != after_hashes:
                raise RuntimeError("Stage J repair attempted to modify immutable anchors; repair rejected")
            delivered_after = repair_package / "workspace" / "deliverable"
            deliverable_after = {p.relative_to(delivered_after).as_posix(): _sha(p)
                                 for p in delivered_after.rglob("*") if p.is_file()} if delivered_after.exists() else {}
            if deliverable_before != deliverable_after:
                raise RuntimeError("Stage J repair modified the historical solver deliverable; repair rejected")
            if any(path.is_symlink() for path in scenario_dir.rglob("*")):
                raise RuntimeError("Stage J repair created a symlink in its workspace; repair rejected")
            lineage_update = _read_json(repair_lineage)
            updated_lineage = lineage_update.get("lineage_entries") if isinstance(lineage_update, dict) else None
            if not isinstance(updated_lineage, list) or any(not isinstance(item, dict) for item in updated_lineage):
                raise ValueError("Stage J repair lineage-memory.json must contain a lineage_entries array of objects")
            lineage_entries = updated_lineage
            prompt_path = repair_package / "workspace" / "task" / "task_prompt.md"
            rubric_path = repair_package / "authoring" / "rubric.json"
            if not prompt_path.is_file():
                raise ValueError("Stage J repair removed required workspace/task/task_prompt.md")
            updated_rubric = _read_json(rubric_path)
            _validate_rubric(updated_rubric)
            package_synthetic = repair_package / "workspace" / "synthetic"
            manifest_path = package_synthetic / "manifest.json"
            if not manifest_path.is_file():
                raise ValueError("Stage J repair removed required synthetic/manifest.json")
            manifest = _read_json(manifest_path)
            digests = {p.relative_to(package_synthetic).as_posix(): _sha(p)
                       for p in sorted(package_synthetic.rglob("*")) if p.is_file() and p != manifest_path}
            if not isinstance(manifest, dict) or set(manifest) != {"version", "files"} or manifest.get("version") != 1:
                raise ValueError("Stage J repair synthetic manifest must use the version 1 schema")
            manifest["files"] = [{"path": name, "sha256": digest} for name, digest in digests.items()]
            _write_json(manifest_path, manifest)
            _refresh_package_manifest(repair_package, original_package_manifest)
            shutil.rmtree(after_dir)
            after_review_files = {**review_files, "repair-log.json": repair_log_data,
                                  "repair-result.json": repair_result}
            _copy_repair_snapshot(after_dir, repair_package, round_dir / "glm", after_review_files)
            changed_files = _write_workspace_diff(baseline_dir, after_dir, diff_dir)
            _write_json(round_dir / "repair-result.json", repair_result)
            report["rounds"][-1]["repair"] = {
                "result": str(round_dir / "repair-result.json"),
                "transcript": repair_result.get("transcript"),
                "before_snapshot": str(baseline_dir),
                "after_snapshot": str(after_dir),
                "diff_json": str(round_dir / "repair-diff" / "workspace-diff.json"),
                "diff_patch": str(round_dir / "repair-diff" / "workspace-diff.patch"),
                "changed_files": changed_files,
            }
            if repair_result["status"] != "discarded":
                shutil.rmtree(working_package)
                shutil.copytree(repair_package, working_package)
            _write_json(round_dir / "repair-result.json", repair_result)
            if progress:
                progress({"stage": "J/repair", "state": repair_result["status"], "message": f"Stage J repair returned {repair_result['status']}",
                          "artifact": str(repair_log)})
            if repair_result["status"] == "discarded":
                final_disposition = "discarded"
                report["discard_reason"] = repair_result.get("notes_for_next_pass", "Stage J repair determined the scenario cannot be repaired safely.")
                break
            repair_round += 1
        report["status"] = final_disposition
        report["glm_cost_target_usd"] = float(os.environ.get("GLM_STAGE_J_TARGET_COST_USD", DEFAULT_GLM_SOFT_TARGET_USD))
        report["glm_hard_cost_limit_usd"] = float(os.environ.get("GLM_STAGE_J_MAX_COST_USD", DEFAULT_GLM_HARD_LIMIT_USD))
        report["glm_hard_cost_limit_per_attempt_usd"] = report["glm_hard_cost_limit_usd"]
        report["glm_max_total_solver_cost_usd"] = report["glm_hard_cost_limit_usd"] * MAX_VERIFICATION_ROUNDS
        report["estimated_glm_cost_usd"] = glm_spend_usd
        report["glm_repair_cost_limit_per_round_usd"] = float(os.environ.get("GLM_STAGE_J_REPAIR_MAX_COST_USD", DEFAULT_REPAIR_COST_USD))
        report["glm_repair_max_total_cost_usd"] = report["glm_repair_cost_limit_per_round_usd"] * (MAX_VERIFICATION_ROUNDS - 1)
        report["glm_max_total_cost_usd"] = report["glm_max_total_solver_cost_usd"] + report["glm_repair_max_total_cost_usd"]
        report["estimated_glm_repair_cost_usd"] = repair_glm_spend_usd
        report["estimated_glm_total_cost_usd"] = glm_spend_usd + repair_glm_spend_usd
        report["glm_agent_turn_limit"] = None
        report["glm_cost_budget_scope"] = "per_solver_attempt; reset after repair"
        report["solver_timeout_seconds"] = SOLVER_TIMEOUT_SECONDS
        report["glm_solved"] = last_rubric_pass
        report["accepted"] = final_disposition == "accepted"
        report["glm_submitted"] = any(r.get("glm", {}).get("status") == "solved" for r in report["rounds"])
        report["benchmark_retained"] = final_disposition != "discarded"
        report["unresolved_defect_count"] = last_repairable_count if final_disposition == "discarded" else 0
        report["completed_at_utc"] = datetime.now(timezone.utc).isoformat()
        lineage_entries.append({"task_id": task_id, "outcome": final_disposition,
            "anchors": anchor_metadata.get("anchors", []), "stage_j_output": str(output_dir)})
        _write_json(lineage_memory, {"lineage_entries": lineage_entries})
        _write_json(output_dir / "report.json", report)
        _write_json(output_dir / "status.json", {"status": final_disposition, "glm_solved": report["glm_solved"],
            "benchmark_retained": report["benchmark_retained"], "report": str((output_dir / "report.json").resolve())})
        if progress:
            progress({"stage": "J", "state": "completed", "message": f"final status={final_disposition}; glm_solved={report['glm_solved']}; retained={report['benchmark_retained']}",
                      "artifact": str(output_dir / "report.json")})
        return output_dir / "report.json"
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["estimated_glm_cost_usd"] = glm_spend_usd
        report["estimated_glm_repair_cost_usd"] = repair_glm_spend_usd
        report["estimated_glm_total_cost_usd"] = glm_spend_usd + repair_glm_spend_usd
        report["glm_cost_budget_scope"] = "per_solver_attempt; reset after repair"
        report["glm_repair_cost_limit_per_round_usd"] = DEFAULT_REPAIR_COST_USD
        report["completed_at_utc"] = datetime.now(timezone.utc).isoformat()
        _write_json(output_dir / "report.json", report)
        _write_json(output_dir / "status.json", {"status": "failed", "error": report["error"],
            "report": str((output_dir / "report.json").resolve())})
        if not any(isinstance(item, dict) and item.get("stage_j_output") == str(output_dir) for item in lineage_entries):
            lineage_entries.append({"task_id": task_id, "outcome": "failed", "anchors": anchor_metadata.get("anchors", []),
                                    "stage_j_output": str(output_dir), "error": report["error"]})
            _write_json(lineage_memory, {"lineage_entries": lineage_entries})
        raise
