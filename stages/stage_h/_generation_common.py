"""Shared Stage H task-package validation and filesystem helpers."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path, PurePosixPath
from typing import Any

from infra.repository_source import (
    MAX_SOURCE_FILE_BYTES,
    MAX_SOURCE_REPOSITORY_BYTES,
    RepositorySourceError,
    repository_tree_manifest,
)
from ..stage_f import _parse_json, _validate_spec
from .package_contract import validate_package_layout, validate_task_runtime_manifest

PROMPT_PATH = Path(__file__).resolve().parents[2] / "prompts" / "stage_h_task_implementer.md"

ROLES = {"solver_visible", "solutions", "grader", "authoring"}

ROLE_DIRS = {
    "solver_visible": "workspace",
    "solutions": "solutions",
    "grader": "grader",
    "authoring": "authoring",
}

MAX_FILE_BYTES = 16 * 1024 * 1024

MAX_PACKAGE_BYTES = 100 * 1024 * 1024

def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

def _safe_relative_path(value: Any) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\x00" in value or "\\" in value:
        raise ValueError(f"unsafe Stage H file path: {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError(f"Stage H file path must be a clean relative path: {value!r}")
    return path

def _validate_approval(spec_path: Path, approval_status_path: Path,
                       repository_selection: dict | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    status = json.loads(approval_status_path.read_text(encoding="utf-8"))
    allowed_statuses = {"spec_approved_by_reviser_loop", "spec_proceeding_after_review_limit"}
    if not isinstance(status, dict) or status.get("status") not in allowed_statuses:
        raise ValueError(
            "Stage H requires a Stage G status of 'spec_approved_by_reviser_loop' "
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
    # Stage H does not have the accepted idea at hand, so it checks the spec's own structure
    # Keep the sampled topic labels fixed while allowing later stages to refine
    # the requested outcome and challenge as the package is made buildable.
    fixed_idea = {key: spec.get(key) for key in ("category", "subcategory", "solver_must_derive", "solver_is_told", "dependency_graph")}
    fixed_idea["repository_selection"] = repository_selection
    _validate_spec(spec, fixed_idea)
    return spec, status

def _render_prompt(
    spec: dict[str, Any],
    review_context: dict[str, Any] | None = None,
    stage_e_report: dict[str, Any] | None = None,
) -> str:
    template = PROMPT_PATH.read_text(encoding="utf-8")
    review = review_context or {"review_rounds": []}
    return (
        template
        .replace("{{STAGE_G_SPEC_JSON}}", json.dumps(spec, indent=2, ensure_ascii=False))
        .replace("{{STAGE_G_REVIEW_JSON}}", json.dumps(review, indent=2, ensure_ascii=False))
        .replace("{{STAGE_E_INVENTORY_JSON}}", json.dumps(stage_e_report or {}, indent=2, ensure_ascii=False))
    )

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
    generations = summary.get("generations", []) if isinstance(summary, dict) else []
    for generation in generations:
        if not isinstance(generation, dict):
            continue
        generation_number = generation.get("generation")
        for review_type in ("spec_review_rounds", "information_review_rounds"):
            for item in generation.get(review_type, []):
                if not isinstance(item, dict):
                    continue
                review_rounds.append({
                    "generation": generation_number,
                    "review_type": review_type,
                    **{key: item[key] for key in ("reviewer", "decision", "findings", "changes") if key in item},
                })
    return {
        "stage_g_status": status.get("status"),
        "review_summary_status": summary.get("status") if isinstance(summary, dict) else None,
        "reviewers_used": summary.get("reviewers_used") if isinstance(summary, dict) else None,
        "review_rounds": review_rounds,
    }

def _implementation_validation(value: dict[str, Any]) -> tuple[list[dict[str, str]], list[str]]:
    """Collect all detectable package-contract errors in one pass."""
    from infra.json_validation import collect_issues
    from stages.response_schemas import H_PACKAGE
    issues = collect_issues(value, H_PACKAGE)
    if issues:
        return [], [f"{issue.path}: {issue.message}" for issue in issues]
    errors: list[str] = []
    expected = {"decision", "summary", "blocking_questions", "implementation_notes", "files"}
    if not isinstance(value, dict):
        return [], ["Stage H response must be a JSON object"]
    if set(value) != expected:
        errors.append(f"Stage H response must contain exactly: {sorted(expected)}")
    decision = value.get("decision")
    if not isinstance(decision, str) or decision not in {"ready", "blocked"}:
        errors.append("Stage H decision must be 'ready' or 'blocked'")
    if not isinstance(value.get("summary"), str) or not value["summary"].strip():
        errors.append("Stage H summary must be a non-empty string")
    for field in ("blocking_questions", "implementation_notes"):
        items = value.get(field)
        if not isinstance(items, list):
            errors.append(f"Stage H {field} must be an array")
        elif any(not isinstance(item, str) or not item.strip() for item in items):
            errors.append(f"Stage H {field} must contain only non-empty strings")

    raw_files = value.get("files")
    if not isinstance(raw_files, list):
        errors.append("Stage H files must be an array")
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
            errors.append(f"duplicate Stage H output path: {role}/{relative}")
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
            errors.append(f"Stage H file exceeds {MAX_FILE_BYTES} bytes: {role}/{relative}")
        total_bytes += size
        roles_present.add(role)
        files.append({"role": role, "path": relative.as_posix(),
                      "purpose": purpose if isinstance(purpose, str) else "", "content": content})
    if total_bytes > MAX_PACKAGE_BYTES:
        errors.append(f"Stage H package exceeds maximum total size of {MAX_PACKAGE_BYTES} bytes")

    if decision == "blocked":
        questions = value.get("blocking_questions")
        if not isinstance(questions, list) or not questions or files:
            errors.append("a blocked Stage H result needs questions and must not contain files")
    elif decision == "ready":
        questions = value.get("blocking_questions")
        if isinstance(questions, list) and questions:
            errors.append("a ready Stage H result cannot have blocking questions")
        missing_roles = ROLES - roles_present
        if missing_roles:
            errors.append(f"ready Stage H result is missing file roles: {sorted(missing_roles)}")

        summaries = [
            item for item in files
            if item["role"] == "authoring" and item["path"] == "plain_language_summary.md"
        ]
        if len(summaries) != 1:
            errors.append("ready Stage H result must include exactly one authoring/plain_language_summary.md")
        else:
            bullet_lines = [
                line for line in summaries[0]["content"].splitlines()
                if re.match(r"^-\s+\S", line)
            ]
            if not 10 <= len(bullet_lines) <= 20:
                errors.append(
                    "authoring/plain_language_summary.md must contain 10 to 20 Markdown bullets using '- '"
                )

        manifests = [x for x in files if x["role"] == "authoring" and x["path"] == "verification.json"]
        if len(manifests) != 1:
            errors.append("ready Stage H result must include exactly one authoring/verification.json manifest")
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
                _, manifest_errors = validate_task_runtime_manifest(
                    data, authoring_files, role_files=role_files,
                )
                errors.extend(manifest_errors)
        if not any(x["role"] == "authoring" and x["path"] == "image/requirements.in" for x in files):
            errors.append("ready Stage H result must include authoring/image/requirements.in")

        rubrics = [x for x in files if x["role"] == "authoring" and x["path"] == "rubric.json"]
        if len(rubrics) != 1:
            errors.append("ready Stage H result must include exactly one authoring/rubric.json")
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
            errors.append("ready Stage H result must include exactly one workspace/synthetic/manifest.json")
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
            if role == "solver_visible" and (relative == "repository" or relative.startswith("repository/")):
                # The pinned source tree has its own byte and integrity manifest;
                # it is not model-authored package output.
                continue
            if role == "solver_visible" and (relative == ".taskforge-verification" or relative.startswith(".taskforge-verification/")):
                continue
            content = path.read_text(encoding="utf-8")
            size = len(content.encode("utf-8"))
            if size > MAX_FILE_BYTES:
                raise ValueError(f"Stage H file exceeds {MAX_FILE_BYTES} bytes: {role}/{relative}")
            total_bytes += size
            if total_bytes > MAX_PACKAGE_BYTES:
                raise ValueError(f"Stage H package exceeds {MAX_PACKAGE_BYTES} bytes")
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
    """Run all deterministic Stage H package checks and report every finding."""
    candidate = response or {
        "decision": "ready",
        "summary": "In-progress Stage H package preflight.",
        "blocking_questions": [],
        "implementation_notes": [],
    }
    if candidate.get("decision") != "blocked":
        _write_synthetic_manifest(package_root, purposes)
    files = _collect_package_files(package_root, purposes)
    _, errors = _implementation_validation({**candidate, "files": files})
    repository_root = package_root / ROLE_DIRS["solver_visible"] / "repository"
    if repository_root.exists():
        try:
            repository_tree_manifest(repository_root)
        except (OSError, RepositorySourceError, ValueError) as exc:
            errors.append(f"pinned repository source is invalid: {exc}")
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
