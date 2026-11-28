"""Stage I provider dispatcher. Claude Code on GLM is default; direct providers remain available."""
from __future__ import annotations

import os
import json
import hashlib
from datetime import datetime, timezone
from pathlib import Path

from .stage_i_claude import ROLE_DIRS, _collect_package_files, _write_synthetic_manifest


def _write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _mark_package_status(output_dir: Path, status_value: str, report_path: Path | None = None) -> None:
    status_path = output_dir / "status.json"
    status = json.loads(status_path.read_text(encoding="utf-8"))
    status["status"] = status_value
    status["updated_at_utc"] = datetime.now(timezone.utc).isoformat()
    if report_path is not None:
        status["verification_report"] = str(report_path.resolve())
    status["next_step"] = "Stage J solver and curation" if status_value == "implementation_verified" else "repair or review required"
    _write_json(status_path, status)
    manifest_path = output_dir / "task-package" / "manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["implementation_status"] = status_value.removeprefix("implementation_")
        _write_json(manifest_path, manifest)


def _make_runtime_verifier(output_dir: Path, spec_path: Path, approval_status_path: Path):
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
        _write_json(output_dir / "task-package" / "manifest.json", {
            "task_id": spec["task_id"], "title": spec["title"], "category": spec["category"],
            "subcategory": spec["subcategory"], "source_spec": str(spec_path),
            "approval_status": approval.get("status"), "implementation_status": "generated_unverified",
            "files": manifest_files,
        })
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
        return json.loads(report_path.read_text(encoding="utf-8"))

    return verify_package


async def _verify_and_repair(output_dir: Path, spec_path: Path, approval_status_path: Path, provider: str, verifier) -> Path:
    """Stage I owns runtime verification, bounded repair, and the final read-only gate."""
    from .package_verification import run_package_verification

    status_path = output_dir / "status.json"
    current = json.loads(status_path.read_text(encoding="utf-8"))
    if current.get("status") != "implementation_generated_unverified":
        return output_dir / "implementation-review.json"
    _mark_package_status(output_dir, "implementation_verifying")
    first_report = run_package_verification(output_dir, output_dir / "verification" / "initial")
    first = json.loads(first_report.read_text(encoding="utf-8"))
    if first.get("automated_status") == "passed":
        _mark_package_status(output_dir, "implementation_verified", first_report)
        return output_dir / "task-package" / "manifest.json"

    _mark_package_status(output_dir, "implementation_repairing", first_report)
    from .stage_i_claude import run_stage_i_repair

    repair_error = None
    try:
        await run_stage_i_repair(
            output_dir,
            spec_path,
            first_report,
            verifier=verifier,
            glm_mode=provider in {"claude-code-glm", "glm"},
            budget_usd=0.60,
        )
    except Exception as exc:
        repair_error = {"type": type(exc).__name__, "message": str(exc)}
        _write_json(output_dir / "repair-agent-error.json", repair_error)
    # This final run is deliberately fresh and read-only. It becomes the sole gate
    # for whether the package can proceed to the renamed Stage J.
    final_report = run_package_verification(output_dir, output_dir / "verification" / "final")
    final = json.loads(final_report.read_text(encoding="utf-8"))
    if repair_error:
        _write_json(output_dir / "repair-agent-error.json", repair_error)
    final_status = "implementation_verified" if final.get("automated_status") == "passed" else "implementation_unverified"
    _mark_package_status(output_dir, final_status, final_report)
    return output_dir / "task-package" / "manifest.json"


async def run_stage_i(
    spec_path: Path,
    approval_status_path: Path,
    output_dir: Path,
    *,
    provider: str | None = None,
) -> Path:
    selected = (provider or os.environ.get("TASKFORGE_STAGE_I_PROVIDER", "claude-code-glm")).strip().lower()
    if selected == "glm":
        from .stage_i_glm import run_stage_i_glm

        verifier = _make_runtime_verifier(output_dir, spec_path, approval_status_path)
        await run_stage_i_glm(spec_path, approval_status_path, output_dir, verifier=verifier)
        return await _verify_and_repair(output_dir, spec_path, approval_status_path, selected, verifier)
    if selected in {"claude", "claude-code-glm"}:
        from .stage_i_claude import run_stage_i as run_stage_i_claude

        verifier = _make_runtime_verifier(output_dir, spec_path, approval_status_path)
        await run_stage_i_claude(spec_path, approval_status_path, output_dir, provider=selected, verifier=verifier)
        return await _verify_and_repair(output_dir, spec_path, approval_status_path, selected, verifier)
    raise ValueError("Stage I provider must be 'claude-code-glm', 'glm', or 'claude'")
