"""Stage H task-package generation and verification orchestration."""
from __future__ import annotations

from infra.stage_h_environment import task_authoring_profile
from infra.stage_h_dependencies import effective_environment_plan

import json
import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ._generation_common import ROLE_DIRS, _collect_package_files, _write_synthetic_manifest
from infra.repository_source import (
    MAX_SOURCE_FILE_BYTES,
    MAX_SOURCE_REPOSITORY_BYTES,
    stage_e_repository_source,
)
from infra.pipeline_limits import agent_limits
from infra.calibration import calibration_metadata


def _write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _mark_package_status(output_dir: Path, status_value: str, report_path: Path | None = None) -> None:
    status_path = output_dir / "status.json"
    status = json.loads(status_path.read_text(encoding="utf-8"))
    status["status"] = status_value
    status["updated_at_utc"] = datetime.now(timezone.utc).isoformat()
    if report_path is not None:
        status["verification_report"] = str(report_path.resolve())
    status["next_step"] = "Stage I refinement loop" if status_value == "implementation_useable" else "repair or review required"
    _write_json(status_path, status)
    manifest_path = output_dir / "task-package" / "manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["implementation_status"] = status_value.removeprefix("implementation_")
        _write_json(manifest_path, manifest)


def _make_runtime_verifier(output_dir: Path, spec_path: Path, approval_status_path: Path,
                           source_repository: dict[str, Any] | None = None):
    """Create the shared callable exposed to authoring and repair agents as an MCP tool."""
    calls = 0

    def verify_package(package_root: Path, purposes: dict) -> dict:
        nonlocal calls
        from .package_verification import run_package_verification

        for role_dir in ROLE_DIRS.values():
            (package_root / role_dir).mkdir(parents=True, exist_ok=True)
        _write_synthetic_manifest(package_root, purposes)
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        approval = json.loads(approval_status_path.read_text(encoding="utf-8"))
        files = _collect_package_files(package_root, purposes)
        manifest_files = []
        for item in files:
            rel = Path(ROLE_DIRS[item["role"]]) / item["path"]
            manifest_files.append({"role": item["role"], "path": rel.as_posix(),
                                  "purpose": item.get("purpose", "package file"),
                                  "sha256": hashlib.sha256(item["content"].encode("utf-8")).hexdigest()})
        manifest = {
            "task_id": spec["task_id"], "title": spec["title"], "category": spec["category"],
            "subcategory": spec["subcategory"], "source_spec": str(spec_path),
            "approval_status": approval.get("status"), "implementation_status": "generated_unverified",
            "files": manifest_files,
            "environment_plan": effective_environment_plan(spec["environment_plan"], output_dir),
        }
        if source_repository is not None:
            manifest["source_repository"] = source_repository
        if spec.get("history_plan") is not None:
            manifest["history_plan"] = spec["history_plan"]
        _write_json(output_dir / "task-package" / "manifest.json", manifest)
        status_path = output_dir / "status.json"
        if not status_path.exists():
            _write_json(status_path, {"status": "implementation_generated_unverified",
                                      "stage_g_spec": str(spec_path),
                                      "approval_status": str(approval_status_path)})
        while True:
            calls += 1
            report_dir = output_dir / "verification" / f"agent-run-{calls}"
            if not report_dir.exists():
                break
        report_path = run_package_verification(output_dir, report_dir)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        workspace_report_dir = f"/workspace/.taskforge-verification/agent-run-{calls}"
        return {
            "status": report.get("status"),
            "automated_status": report.get("automated_status"),
            "summary": report.get("summary"),
            "failed_cases": [
                item.get("name") for item in report.get("checks", [])
                if isinstance(item, dict) and item.get("passed") is False
            ],
            "report_path": f"{workspace_report_dir}/report.json",
            "markdown_report_path": f"{workspace_report_dir}/report.md",
            "report_bytes": report_path.stat().st_size,
        }

    return verify_package


async def _verify_and_repair(output_dir: Path, spec_path: Path, approval_status_path: Path,
                             verifier, progress: Callable[[dict[str, Any]], None] | None = None) -> Path:
    """Stage H owns runtime verification, bounded SDK repair, and the final read-only gate."""
    from .package_verification import run_package_verification

    status_path = output_dir / "status.json"
    current = json.loads(status_path.read_text(encoding="utf-8"))
    if current.get("status") != "implementation_generated_unverified":
        return output_dir / "implementation-review.json"
    manifest_path = output_dir / "task-package" / "manifest.json"

    def sync_dependencies() -> None:
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            spec = json.loads(spec_path.read_text(encoding="utf-8"))
            manifest["environment_plan"] = effective_environment_plan(spec["environment_plan"], output_dir)
            _write_json(manifest_path, manifest)

    sync_dependencies()
    _mark_package_status(output_dir, "implementation_verifying")
    first_report = run_package_verification(output_dir, output_dir / "verification" / "initial")
    first = json.loads(first_report.read_text(encoding="utf-8"))
    if first.get("infrastructure_error"):
        from infra.setup_diagnostics import InfrastructureError
        raise InfrastructureError(first["infrastructure_error"])
    if first.get("automated_status") == "passed":
        _mark_package_status(output_dir, "implementation_useable", first_report)
        return output_dir / "task-package" / "manifest.json"

    _mark_package_status(output_dir, "implementation_repairing", first_report)
    from ._generation_claude import run_task_package_repair_claude

    repair_error = None
    try:
        await run_task_package_repair_claude(
            output_dir,
            spec_path,
            first_report,
            verifier=verifier,
            budget_usd=agent_limits("H", "package_repair")["cost_limit_usd"],
            progress=progress,
        )
    except Exception as exc:
        repair_error = {"type": type(exc).__name__, "message": str(exc)}
        _write_json(output_dir / "repair-agent-error.json", repair_error)
    # This final run is deliberately fresh and read-only. It becomes the sole gate
    # for whether the package can proceed to the renamed Stage I.
    sync_dependencies()
    final_report = run_package_verification(output_dir, output_dir / "verification" / "final")
    final = json.loads(final_report.read_text(encoding="utf-8"))
    if final.get("infrastructure_error"):
        from infra.setup_diagnostics import InfrastructureError
        raise InfrastructureError(final["infrastructure_error"])
    if repair_error:
        _write_json(output_dir / "repair-agent-error.json", repair_error)
    final_status = "implementation_useable" if final.get("automated_status") == "passed" else "implementation_unuseable"
    _mark_package_status(output_dir, final_status, final_report)
    return output_dir / "task-package" / "manifest.json"


async def run_task_package_generation(
    spec_path: Path,
    approval_status_path: Path,
    output_dir: Path,
    *,
    stage_e_report: dict[str, Any] | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    calibration_version: str | None = "v1",
) -> Path:
    from ._generation_claude import run_task_package_generation_claude

    source = stage_e_repository_source(stage_e_report)
    source_repository = None if source is None else {
        **{key: source[key] for key in (
            "url", "owner_and_name", "pinned_commit_sha", "file_count", "symlink_count",
            "total_bytes", "tree_sha256",
        )},
        "path": "workspace/repository",
        "checked_out_commit_sha": source["pinned_commit_sha"],
        "git_metadata_included": bool(task_authoring_profile(source, json.loads(spec_path.read_text(encoding="utf-8")).get("history_plan")).get("include_git_history")),
        "maximum_total_bytes": MAX_SOURCE_REPOSITORY_BYTES,
        "maximum_file_bytes": MAX_SOURCE_FILE_BYTES,
    }
    verifier = _make_runtime_verifier(output_dir, spec_path, approval_status_path, source_repository)
    await run_task_package_generation_claude(
        spec_path, approval_status_path, output_dir, verifier=verifier,
        stage_e_report=stage_e_report, progress=progress,
        calibration_version=calibration_version,
    )
    from .h_reviewer import run_h_reviewer

    current = json.loads((output_dir / "status.json").read_text(encoding="utf-8"))
    if current.get("status") == "implementation_generated_unverified":
        await run_h_reviewer(output_dir, spec_path, approval_status_path, verifier, source_repository, progress)
    metadata = calibration_metadata(calibration_version)
    _write_json(output_dir / "calibration.json", metadata)
    package_manifest_path = output_dir / "task-package" / "manifest.json"
    if package_manifest_path.is_file():
        package_manifest = json.loads(package_manifest_path.read_text(encoding="utf-8"))
        package_manifest.update(metadata)
        _write_json(package_manifest_path, package_manifest)
    provenance_path = output_dir / "provenance.json"
    if provenance_path.is_file():
        provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
        provenance.update(metadata)
        _write_json(provenance_path, provenance)
    return await _verify_and_repair(output_dir, spec_path, approval_status_path, verifier, progress)
