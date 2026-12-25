"""Build and verify a task package in Docker for Stage H and Stage I."""
from __future__ import annotations

from infra.backends.sandbox.runtime import runtime_flags
from infra.setup_diagnostics import (package_setup_diagnostic, raise_for_runtime_error, InfrastructureError)

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from functools import lru_cache
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from .task_package_generation import ROLE_DIRS
from .package_contract import PackageContractError, validate_package_layout, validate_task_runtime_manifest
from infra.repository_source import repository_tree_manifest
from infra.dependency_plan import parse_environment_plan
from infra.stage_h_environment import task_authoring_profile, prepare_authoring_image, repository_requirements
from workflows.submission import resolve_finish_files

MAX_LOG_CHARS = 50_000
DEFAULT_TIMEOUT_SECONDS = 1800
DEFAULT_MEMORY_MB = 4096
DEFAULT_CPUS = 2
DEFAULT_PIDS_LIMIT = 256
_DOCKER_CONFIG_TEMP: tempfile.TemporaryDirectory | None = None
_DOCKER_CONFIG_LOCK = threading.Lock()


class PackageVerificationError(RuntimeError):
    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        self.details = details or {}
        super().__init__(message)


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _safe_relative_path(value: Any) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise ValueError(f"unsafe workspace path: {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError(f"workspace path must be clean and relative: {value!r}")
    return path


def _load_manifest(package_dir: Path) -> dict[str, Any]:
    manifest_path = package_dir / "authoring" / "verification.json"
    try:
        value = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"required verification manifest is missing: {manifest_path}") from exc
    image_root = package_dir / "authoring" / "image"
    requirements_files: dict[str, str] = {}
    if image_root.is_dir():
        for path in image_root.rglob("*"):
            if path.is_file() and not path.is_symlink():
                try:
                    requirements_files[path.relative_to(image_root).as_posix()] = path.read_text(encoding="utf-8")
                except (OSError, UnicodeError):
                    pass
    role_files: dict[str, set[str]] = {}
    for role, relative_root in ROLE_DIRS.items():
        root = package_dir / relative_root
        role_files[role] = {
            path.relative_to(root).as_posix()
            for path in root.rglob("*") if path.is_file() and not path.is_symlink()
        } if root.is_dir() else set()
    config, errors = validate_task_runtime_manifest(value, requirements_files, role_files=role_files)
    if errors:
        raise PackageContractError(errors)
    assert config is not None
    return config


@lru_cache(maxsize=1)
def _docker_context_name() -> str:
    """Resolve the selected context while preserving Docker Desktop's context routing."""
    configured_context = os.environ.get("DOCKER_CONTEXT")
    if configured_context:
        return configured_context
    command = ["docker", "context", "show"]
    try:
        result = subprocess.run(
            command,
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
            env=os.environ.copy(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"could not resolve the active Docker context: {exc}") from exc
    context_name = result.stdout.strip()
    if result.returncode != 0 or not context_name:
        detail = result.stderr.strip() or "Docker returned no context name"
        raise RuntimeError(f"could not resolve the active Docker context name: {detail}")
    return context_name


def _isolated_docker_config_dir(context_name: str | None = None) -> str:
    """Expose Docker CLI settings and context, excluding proxy env injection."""
    global _DOCKER_CONFIG_TEMP
    if _DOCKER_CONFIG_TEMP is None:
        with _DOCKER_CONFIG_LOCK:
            if _DOCKER_CONFIG_TEMP is None:
                docker_home = Path(os.environ.get("HOME", str(Path.home()))).expanduser()
                source_config = Path(
                    os.environ.get("DOCKER_CONFIG", str(docker_home / ".docker"))
                ).expanduser()
                temporary = tempfile.TemporaryDirectory(prefix="taskforge-docker-config-")
                safe_config = Path(temporary.name)
                source_contexts = source_config / "contexts"
                if source_contexts.is_dir():
                    (safe_config / "contexts").symlink_to(source_contexts, target_is_directory=True)
                config_file = source_config / "config.json"
                if config_file.is_file():
                    try:
                        source_settings = json.loads(config_file.read_text(encoding="utf-8"))
                    except (OSError, UnicodeError, json.JSONDecodeError):
                        source_settings = {}
                else:
                    source_settings = {}
                safe_settings = dict(source_settings) if isinstance(source_settings, dict) else {}
                # Docker can inject values from this section into containers.
                # Keep the user's other CLI/context settings but omit proxies.
                safe_settings.pop("proxies", None)
                if context_name:
                    safe_settings["currentContext"] = context_name
                (safe_config / "config.json").write_text(
                    json.dumps(safe_settings, indent=2) + "\n", encoding="utf-8"
                )
                _DOCKER_CONFIG_TEMP = temporary
    assert _DOCKER_CONFIG_TEMP is not None
    return _DOCKER_CONFIG_TEMP.name


def _bind_mount_sources(argv: list[str]) -> list[str]:
    """Return host paths used by Docker bind mounts in an argv vector."""
    sources: list[str] = []
    for index, argument in enumerate(argv[:-1]):
        if argument != "--mount":
            continue
        options = argv[index + 1]
        if "type=bind" not in options.split(","):
            continue
        for option in options.split(","):
            key, separator, value = option.partition("=")
            if separator and key in {"src", "source"} and value:
                sources.append(value)
                break
    return sources


def _host_path_state(raw_path: str) -> dict[str, Any]:
    """Capture whether the Mac can see a bind source and its exact path casing."""
    path = Path(raw_path)
    state: dict[str, Any] = {
        "path": raw_path,
        "exists": path.exists(),
        "is_file": path.is_file(),
        "is_directory": path.is_dir(),
        "is_symlink": path.is_symlink(),
        "exact_case_matches": None,
    }
    try:
        stat = path.stat()
    except OSError as exc:
        state["stat_error"] = f"{type(exc).__name__}: {exc}"
    else:
        state["inode"] = stat.st_ino
        state["modified_ns"] = stat.st_mtime_ns

    if not path.is_absolute():
        state["case_check_error"] = "bind source is not an absolute path"
        return state
    current = Path(path.anchor)
    mismatches: list[dict[str, str]] = []
    missing_component: str | None = None
    try:
        for component in path.parts[1:]:
            entries = os.listdir(current)
            if component in entries:
                current /= component
                continue
            actual = next((entry for entry in entries if entry.casefold() == component.casefold()), None)
            if actual is not None:
                mismatches.append({"parent": str(current), "requested": component, "actual": actual})
                current /= actual
            else:
                missing_component = str(current / component)
                break
    except OSError as exc:
        state["case_check_error"] = f"{type(exc).__name__}: {exc}"
    else:
        state["exact_case_matches"] = not mismatches and missing_component is None
        if mismatches:
            state["case_mismatches"] = mismatches
        if missing_component:
            state["first_missing_component"] = missing_component
    return state


def _run_process(argv: list[str], timeout: int, *, preserve_full_output: bool = False) -> dict[str, Any]:
    started = time.monotonic()
    bind_sources = _bind_mount_sources(argv)
    bind_sources_before = [_host_path_state(source) for source in bind_sources]
    configured_context = os.environ.get("DOCKER_CONTEXT")
    configured_host = os.environ.get("DOCKER_HOST")
    context_name = configured_context or (None if configured_host else _docker_context_name())
    child_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(Path.home())),
        # Preserve the selected context and Docker CLI settings while excluding
        # proxy rules, which Docker may inject into containers.
        "DOCKER_CONFIG": _isolated_docker_config_dir(context_name),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    if configured_context:
        child_env["DOCKER_CONTEXT"] = configured_context
        docker_connection_mode = f"context:{configured_context}"
    elif configured_host:
        # Respect an explicit host override supplied by the caller.
        child_env["DOCKER_HOST"] = configured_host
        docker_connection_mode = "explicit DOCKER_HOST"
    else:
        # Use the selected context through Docker's config, not a synthesized
        # DOCKER_HOST override. Docker Desktop uses the context path for binds.
        docker_connection_mode = f"context:{context_name}"
    try:
        result = subprocess.run(
            argv,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
            env=child_env,
        )
        raise_for_runtime_error({"returncode": result.returncode, "stderr": result.stderr})
        result_data = {
            "returncode": result.returncode,
            "stdout": result.stdout[-MAX_LOG_CHARS:],
            "stderr": result.stderr[-MAX_LOG_CHARS:],
            "stdout_truncated": len(result.stdout) > MAX_LOG_CHARS,
            "stderr_truncated": len(result.stderr) > MAX_LOG_CHARS,
            "duration_seconds": round(time.monotonic() - started, 3),
            "timed_out": False,
            "docker_connection_mode": docker_connection_mode,
        }
        if preserve_full_output:
            result_data["stdout_full"] = result.stdout
            result_data["stderr_full"] = result.stderr
        if result.returncode != 0 and bind_sources:
            result_data["bind_mount_sources_before"] = bind_sources_before
            result_data["bind_mount_sources_after"] = [_host_path_state(source) for source in bind_sources]
        return result_data
    except subprocess.TimeoutExpired as exc:
        result_data = {
            "returncode": None,
            "stdout": str(exc.stdout or "")[-MAX_LOG_CHARS:],
            "stderr": str(exc.stderr or "")[-MAX_LOG_CHARS:],
            "duration_seconds": round(time.monotonic() - started, 3),
            "timed_out": True,
            "timeout_seconds": timeout,
            "docker_connection_mode": docker_connection_mode,
        }
        if preserve_full_output:
            result_data["stdout_full"] = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            result_data["stderr_full"] = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        if bind_sources:
            result_data["bind_mount_sources_before"] = bind_sources_before
            result_data["bind_mount_sources_after"] = [_host_path_state(source) for source in bind_sources]
        return result_data


def _docker_argv(
    package_dir: Path,
    work_dir: Path,
    config: dict[str, Any],
    command: list[str],
    *,
    include_reference: bool = False,
    alternate_solution_file: str | None = None,
    include_grader: bool = False,
    read_only_workspace: bool = False,
) -> list[str]:
    argv = [
        "docker", "run", "--pull=never", "--rm", *runtime_flags(config), "--read-only", "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--tmpfs", f"/home:rw,nosuid,size=64m",
        "--mount", f"type=bind,src={work_dir.resolve()},dst=/workspace" + (",readonly" if read_only_workspace else ""),
    ]
    if include_reference:
        argv += ["--mount", f"type=bind,src={(package_dir / 'solutions' / 'reference').resolve()},dst=/reference,readonly"]
    if alternate_solution_file:
        alternate_path = package_dir / "solutions" / alternate_solution_file
        if not alternate_path.is_file():
            raise FileNotFoundError(f"alternate solution file is missing: {alternate_path}")
        argv += ["--mount", f"type=bind,src={alternate_path.resolve()},dst=/alternate/{alternate_path.name},readonly"]
    if include_grader:
        argv += ["--mount", f"type=bind,src={(package_dir / 'grader').resolve()},dst=/grader,readonly"]
    argv += ["--workdir=/workspace", config["docker_image"], *command]
    return argv


def _run_task_command(
    package_dir: Path,
    work_dir: Path,
    config: dict[str, Any],
    command: list[str],
    label: str,
    *,
    include_reference: bool = False,
    alternate_solution_file: str | None = None,
    include_grader: bool = False,
    read_only_workspace: bool = False,
) -> dict[str, Any]:
    preserve_full = label.startswith(("solution:reference-attempt-", "build:reference-attempt-"))
    result = _run_process(
        _docker_argv(
            package_dir, work_dir, config, command,
            include_reference=include_reference,
            alternate_solution_file=alternate_solution_file,
            include_grader=include_grader,
            read_only_workspace=read_only_workspace,
        ),
        config["timeout_seconds"],
        preserve_full_output=preserve_full,
    )
    raise_for_runtime_error(result)
    if preserve_full:
        log_dir = Path(config["reference_log_dir"])
        log_dir.mkdir(parents=True, exist_ok=True)
        for stream in ("stdout", "stderr"):
            full_text = result.pop(f"{stream}_full", "")
            log_path = log_dir / f"{label.replace(':', '-')}.{stream}.txt"
            log_path.write_text(full_text, encoding="utf-8")
            result[f"{stream}_log"] = str(log_path.resolve())
            result[f"{stream}_sha256"] = _sha256_file(log_path)
    result["label"] = label
    result["command"] = command
    result["sandbox"] = {
        "network": "disabled",
        "read_only_root": True,
        "memory_mb": config["memory_mb"],
        "cpus": config["cpus"],
        "pids_limit": config["pids_limit"],
        "workspace_read_only": read_only_workspace,
        "reference_mounted": include_reference,
        "alternate_solution_mounted": alternate_solution_file,
        "grader_mounted": include_grader,
    }
    return result


def _grade_case(
    package_dir: Path,
    workspace: Path,
    config: dict[str, Any],
    name: str,
    *,
    expected_pass: bool,
    expected_failed_checks: list[str] | None = None,
    grader_command: list[str] | None = None,
) -> dict[str, Any]:
    result = _run_task_command(
        package_dir, workspace, config, grader_command or config["grader_command"], f"grade:{name}",
        include_grader=True, read_only_workspace=True,
    )
    result["expected_pass"] = expected_pass
    result["checks_outcome"] = False
    result["grader_result"] = None
    # The package grader exits 1 when it correctly rejects a report. Treat the
    # JSON result as authoritative for expected rejections, while still checking
    # that the process exit code agrees with the reported pass/fail value.
    if result["returncode"] in {0, 1}:
        try:
            grader_result = json.loads(result["stdout"])
            if not isinstance(grader_result, dict) or not isinstance(grader_result.get("passed"), bool):
                raise ValueError("grader JSON needs a boolean 'passed' field")
            checks = grader_result.get("checks")
            if not isinstance(checks, list) or not checks or any(
                not isinstance(check, dict)
                or not isinstance(check.get("name"), str)
                or not isinstance(check.get("passed"), bool)
                or not isinstance(check.get("reason"), str)
                or not check["reason"].strip()
                for check in checks
            ):
                raise ValueError("grader JSON checks need name, passed, and non-empty reason fields")
            if grader_result["passed"] != all(check["passed"] for check in checks):
                raise ValueError("grader top-level passed must equal the conjunction of its check results")
            observed = {check["name"] for check in checks if not check["passed"]}
            expected_reason_ok = expected_failed_checks is None or set(expected_failed_checks).issubset(observed)
            expected_returncode = 0 if grader_result["passed"] else 1
            result["grader_result"] = grader_result
            result["checks_outcome"] = grader_result["passed"] == expected_pass and expected_reason_ok
            result["grader_exit_code_matches"] = result["returncode"] == expected_returncode
            if expected_failed_checks is not None:
                result["expected_failed_checks"] = expected_failed_checks
                result["observed_failed_checks"] = sorted(observed)
                result["intended_failure_reason_confirmed"] = expected_reason_ok
        except (json.JSONDecodeError, ValueError) as exc:
            result["grader_protocol_error"] = str(exc)
    result["passed"] = bool(
        result["checks_outcome"] and result.get("grader_exit_code_matches", False)
    )
    return result


def grade_stage_i_submission(
    stage_h_output: Path,
    solver_workspace: Path,
    submitted_files: list[str],
    output_dir: Path,
    *,
    docker_image: str,
) -> dict[str, Any]:
    """Run the task package's Stage H grader against a Stage I submission.

    Submitted files are copied from ``workspace/deliverable`` into a fresh copy
    of the task workspace at their deliverable-relative paths. The grader sees
    that workspace read-only and receives the package grader mount, matching
    the Stage H grading sandbox contract.
    """
    solver_workspace = solver_workspace.resolve()
    package_dir = stage_h_output / "task-package"
    config = _load_manifest(package_dir)
    # Runtime verification builds this image per Stage I run; it is not part of
    # the persisted package manifest loaded above.
    config["docker_image"] = docker_image
    output_dir.mkdir(parents=True, exist_ok=False)
    candidate_workspace = output_dir / "workspace"
    _copy_workspace(package_dir / "workspace", candidate_workspace)
    build_result = None
    if config["build_command"]:
        build_result = _run_task_command(
            package_dir, candidate_workspace, config, config["build_command"], "build:stage-i-submission"
        )
        raise_for_runtime_error(build_result)
        if build_result["returncode"] != 0:
            result = {
                "status": "error", "passed": False, "error": package_setup_diagnostic(build_result) or "workspace build command failed",
                "build": build_result, "submission_mode": "finish", "submitted_files": submitted_files,
            }
            _write_json(output_dir / "result.json", result)
            return result
    deliverable_root = solver_workspace / "deliverable"
    copied: list[dict[str, str]] = []
    for raw_path in submitted_files:
        source = Path(raw_path)
        if source.is_symlink():
            raise ValueError(f"symlink is not allowed in Stage I submitted files: {raw_path!r}")
        path = source.resolve()
        if not path.is_relative_to(deliverable_root) or not path.is_file():
            raise ValueError(f"unsafe or missing Stage I submitted file: {raw_path!r}")
        relative = _safe_relative_path(path.relative_to(deliverable_root).as_posix())
        target = candidate_workspace.joinpath(*relative.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
        copied.append({"deliverable_path": path.relative_to(solver_workspace).as_posix(),
                       "workspace_path": relative.as_posix(), "sha256": _sha256_file(target)})

    return _grade_stage_i_candidate(
        package_dir, candidate_workspace, config, output_dir,
        submission_mode="finish", submitted_files=copied, run_build=False,
        build_result=build_result,
    )


def grade_stage_i_workspace_snapshot(
    stage_h_output: Path,
    solver_workspace: Path,
    output_dir: Path,
    *,
    docker_image: str,
) -> dict[str, Any]:
    """Grade the entire final solver workspace when the solver did not finish.

    The snapshot is copied to an isolated directory and then built/graded with
    the same immutable package grader and Stage I runtime image as a normal
    finish submission. Symlinks are rejected before copying.
    """
    package_dir = stage_h_output / "task-package"
    config = _load_manifest(package_dir)
    config["docker_image"] = docker_image
    workspace = solver_workspace.resolve()
    if not workspace.is_dir() or solver_workspace.is_symlink():
        raise ValueError("solver workspace snapshot must be a real directory")
    for path in workspace.rglob("*"):
        relative = path.relative_to(workspace).as_posix()
        if path.is_symlink() and not (relative == "repository" or relative.startswith("repository/")):
            raise ValueError(f"solver workspace snapshot contains a symlink: {path.relative_to(workspace)}")
    repository_root = workspace / "repository"
    if repository_root.is_symlink():
        raise ValueError("solver workspace repository root must not be a symlink")
    if repository_root.exists():
        repository_tree_manifest(repository_root)
    output_dir.mkdir(parents=True, exist_ok=False)
    candidate_workspace = output_dir / "workspace"
    _copy_workspace(workspace, candidate_workspace)
    snapshot_files = [
        {"path": path.relative_to(workspace).as_posix(), "sha256": _sha256_file(path), "size_bytes": path.stat().st_size}
        for path in sorted(workspace.rglob("*")) if path.is_file()
    ]
    return _grade_stage_i_candidate(
        package_dir, candidate_workspace, config, output_dir,
        submission_mode="workspace_snapshot", submitted_files=snapshot_files, run_build=True,
    )


def _grade_stage_i_candidate(
    package_dir: Path,
    candidate_workspace: Path,
    config: dict[str, Any],
    output_dir: Path,
    *,
    submission_mode: str,
    submitted_files: list[dict[str, Any]],
    run_build: bool,
    build_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if run_build and config["build_command"]:
        build_result = _run_task_command(
            package_dir, candidate_workspace, config, config["build_command"], "build:stage-i-submission"
        )
        raise_for_runtime_error(build_result)
        if build_result["returncode"] != 0:
            result = {
                "status": "error", "passed": False, "error": package_setup_diagnostic(build_result) or "workspace build command failed",
                "build": build_result, "submission_mode": submission_mode,
                "submitted_files": submitted_files,
            }
            _write_json(output_dir / "result.json", result)
            return result

    before_grade = _hash_tree(candidate_workspace)
    grade = _run_task_command(
        package_dir, candidate_workspace, config, config["grader_command"], "grade:stage-i-submission",
        include_grader=True, read_only_workspace=True,
    )
    raise_for_runtime_error(grade)
    grader_result = None
    protocol_error = None
    if grade["returncode"] in {0, 1}:
        try:
            grader_result = json.loads(grade["stdout"])
            if not isinstance(grader_result, dict) or not isinstance(grader_result.get("passed"), bool):
                raise ValueError("grader JSON needs a boolean 'passed' field")
            checks = grader_result.get("checks")
            if not isinstance(checks, list) or not checks or any(
                not isinstance(check, dict)
                or not isinstance(check.get("name"), str)
                or not check["name"].strip()
                or not isinstance(check.get("passed"), bool)
                or not isinstance(check.get("reason"), str)
                or not check["reason"].strip()
                for check in checks
            ):
                raise ValueError("grader JSON checks need name, passed, and non-empty reason fields")
            if grader_result["passed"] != all(check["passed"] for check in checks):
                raise ValueError("grader top-level passed must equal the conjunction of its check results")
            if grade["returncode"] != (0 if grader_result["passed"] else 1):
                raise ValueError("grader exit code does not match its passed value")
        except (json.JSONDecodeError, ValueError) as exc:
            protocol_error = str(exc)
    else:
        protocol_error = f"grader exited with code {grade['returncode']}"
    after_grade = _hash_tree(candidate_workspace)
    result = {
        "status": "completed" if grader_result is not None and before_grade == after_grade else "error",
        "passed": bool(grader_result and grader_result["passed"] and before_grade == after_grade),
        "grader_result": grader_result,
        "grader_execution": grade,
        "grader_protocol_error": protocol_error,
        "grader_mutated_workspace": before_grade != after_grade,
        "build": build_result,
        "submission_mode": submission_mode,
        "submitted_files": submitted_files,
        "workspace_sha256_before_grading": before_grade,
        "workspace_sha256_after_grading": after_grade,
    }
    _write_json(output_dir / "result.json", result)
    return result


def _run_case(
    package_dir: Path,
    original_workspace: Path,
    temp_root: Path,
    config: dict[str, Any],
    case: dict[str, Any],
) -> dict[str, Any]:
    workspace = temp_root / case["name"]
    _copy_workspace(original_workspace, workspace)
    if case.get("fixtures"):
        _apply_solution_fixtures(package_dir, workspace, case["fixtures"])
    # Full grading checks that eval.py generalizes to held-out data and can
    # regenerate the primary report. The reference and alternate commands run
    # their solution from /reference or /alternate, so make that same evaluator
    # available at the workspace path the grader expects.
    evaluator_source: Path | None = None
    if case.get("reference"):
        evaluator_source = package_dir / "solutions" / "reference" / "eval.py"
    elif case.get("solution_file"):
        evaluator_source = package_dir / "solutions" / _safe_relative_path(case["solution_file"])
    if evaluator_source is not None:
        if not evaluator_source.is_file():
            raise FileNotFoundError(f"verification evaluator is missing: {evaluator_source}")
        shutil.copyfile(evaluator_source, workspace / "eval.py")
    reference_evaluator = bool(case.get("reference") and evaluator_source is not None)
    result: dict[str, Any] = {"name": case["name"], "steps": [], "passed": False}
    if config["build_command"]:
        build = _run_task_command(
            package_dir, workspace, config, config["build_command"], f"build:{case['name']}"
        )
        result["steps"].append(build)
        if build["returncode"] != 0:
            result["error"] = package_setup_diagnostic(build) or "workspace build command failed"
            result["solution_ran"] = False if case.get("reference") else None
            return result
    if case.get("setup_command"):
        setup = _run_task_command(
            package_dir, workspace, config, case["setup_command"], f"setup:{case['name']}"
        )
        result["steps"].append(setup)
        if setup["returncode"] != 0:
            result["error"] = package_setup_diagnostic(setup) or "negative-case setup command failed"
            return result
    if case.get("command"):
        before_solution = _file_hashes(workspace)
        solution = _run_task_command(
            package_dir,
            workspace,
            config,
            case["command"],
            f"solution:{case['name']}",
            include_reference=bool(case.get("reference")),
            alternate_solution_file=case.get("solution_file"),
        )
        result["steps"].append(solution)
        result["solution_ran"] = solution["returncode"] == 0
        if solution["returncode"] != 0:
            result["error"] = package_setup_diagnostic(solution) or "solution command failed"
            return result
        if case.get("reference"):
            deliverable = workspace / "deliverable"
            after_solution = _file_hashes(workspace)
            deliverable.mkdir(exist_ok=True)
            submitted_container_paths: list[str] = []
            for relative, digest in after_solution.items():
                if before_solution.get(relative) == digest and not (reference_evaluator and relative == "eval.py"):
                    continue
                source = workspace / relative
                if source.is_symlink() or not source.is_file():
                    raise ValueError(f"reference solution produced an unsupported deliverable: {relative!r}")
                if relative.startswith("deliverable/"):
                    submitted_container_paths.append(f"/workspace/{relative}")
                    continue
                target = deliverable / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
                submitted_container_paths.append(f"/workspace/deliverable/{relative}")
            submitted_files = resolve_finish_files(workspace, submitted_container_paths)
            submission_grade = grade_stage_i_submission(
                package_dir.parent,
                workspace,
                [str(path) for path in submitted_files],
                temp_root / f"{case['name']}-submission-grade",
                docker_image=config["docker_image"],
            )
            result["steps"].append({
                "label": "grade:reference-finish-submission",
                "returncode": 0 if submission_grade.get("passed") else 1,
                "grader_result": submission_grade.get("grader_result"),
                "submission_result": str(temp_root / f"{case['name']}-submission-grade" / "result.json"),
            })
            result["solution_ran"] = solution["returncode"] == 0
            result["grader_passed_reference"] = bool(submission_grade.get("passed"))
            result["grader_mutated_workspace"] = bool(submission_grade.get("grader_mutated_workspace"))
            result["passed"] = bool(submission_grade.get("passed"))
            result["workspace_sha256"] = _hash_tree(workspace, exclude_ephemeral=True)
            if not submission_grade.get("passed"):
                result["error"] = submission_grade.get("error") or "reference finish submission did not pass"
            return result
    before_grade = _hash_tree(workspace)
    grade = _grade_case(
        package_dir,
        workspace,
        config,
        case["name"],
        expected_pass=case["expected_pass"],
        expected_failed_checks=case.get("expected_failed_checks"),
        grader_command=case.get("grader_command"),
    )
    result["steps"].append(grade)
    if case.get("reference"):
        result["grader_passed_reference"] = grade["passed"]
    after_grade = _hash_tree(workspace)
    result["grader_mutated_workspace"] = before_grade != after_grade
    result["passed"] = grade["passed"] and not result["grader_mutated_workspace"]
    result["workspace_sha256"] = after_grade
    if result["grader_mutated_workspace"]:
        result["error"] = "grader changed the solver workspace"
    return result


def _full_step_output(step: dict[str, Any]) -> dict[str, str]:
    outputs: dict[str, str] = {}
    for stream in ("stdout", "stderr"):
        log_path = step.get(f"{stream}_log")
        if isinstance(log_path, str) and Path(log_path).is_file():
            outputs[stream] = Path(log_path).read_text(encoding="utf-8", errors="replace")
        else:
            outputs[stream] = str(step.get(stream, ""))
    return outputs


def _is_ephemeral_path(relative_parts: tuple[str, ...]) -> bool:
    return bool(relative_parts) and (
        ".git" in relative_parts
        or "__pycache__" in relative_parts
        or relative_parts[-1].endswith(".pyc")
    )


def _hash_tree(directory: Path, *, exclude_ephemeral: bool = False) -> str:
    digest = hashlib.sha256()
    for path in sorted(item for item in directory.rglob("*") if item.is_file()):
        relative_path = path.relative_to(directory)
        if exclude_ephemeral and _is_ephemeral_path(relative_path.parts):
            continue
        relative = relative_path.as_posix().encode("utf-8")
        digest.update(relative + b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _file_hashes(directory: Path) -> dict[str, str]:
    return {
        path.relative_to(directory).as_posix(): _sha256_file(path)
        for path in directory.rglob("*")
        if path.is_file() and not path.is_symlink()
    }


def _private_file_overlap(package_dir: Path) -> list[dict[str, str]]:
    visible_hashes: dict[str, str] = {}
    for path in (package_dir / "workspace").rglob("*"):
        if path.is_file():
            visible_hashes[hashlib.sha256(path.read_bytes()).hexdigest()] = path.relative_to(package_dir / "workspace").as_posix()
    overlaps = []
    for role in ("grader", "solutions"):
        for path in (package_dir / role).rglob("*"):
            if path.is_file():
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                if digest in visible_hashes:
                    overlaps.append({
                        "solver_visible_path": visible_hashes[digest],
                        "private_role": role,
                        "private_path": path.relative_to(package_dir / role).as_posix(),
                        "sha256": digest,
                    })
    return overlaps


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _wheel_metadata(wheel_path: Path) -> tuple[str, str]:
    with zipfile.ZipFile(wheel_path) as archive:
        metadata_files = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        if len(metadata_files) != 1:
            raise ValueError(f"wheel must contain exactly one dist-info/METADATA file: {wheel_path.name}")
        metadata = archive.read(metadata_files[0]).decode("utf-8", errors="strict")
    name = next((line.partition(":")[2].strip() for line in metadata.splitlines() if line.startswith("Name:")), None)
    version = next((line.partition(":")[2].strip() for line in metadata.splitlines() if line.startswith("Version:")), None)
    if not name or not version:
        raise ValueError(f"wheel metadata is missing Name or Version: {wheel_path.name}")
    return name, version


def _acquire_wheels(
    package_dir: Path,
    config: dict[str, Any],
    output_dir: Path,
    inferred_requirements: list[str] | None = None,
    *,
    wheelhouse_wait_seconds: int = 0,
    progress: Callable[[dict[str, Any]], None] | None = None,
    stage_label: str = "H",
) -> dict[str, Any]:
    """Download only binary wheels for exact requirements; never install or execute them here."""
    if wheelhouse_wait_seconds < 0:
        raise ValueError("wheelhouse_wait_seconds cannot be negative")
    requirements_source = package_dir / "authoring" / "image" / config["requirements_file"]
    requirements_text = requirements_source.read_text(encoding="utf-8")
    requirements = [
        line.strip() for line in requirements_text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    inferred_requirements = inferred_requirements or []
    dependencies_dir = output_dir / "dependencies"
    dependencies_dir.mkdir(parents=True, exist_ok=True)
    wheelhouse = dependencies_dir / "wheelhouse"
    wheelhouse.mkdir(parents=True, exist_ok=True)
    # Avoid a separate file bind mount from the copied package tree. Docker
    # Desktop reported that source file missing even though it existed on macOS;
    # mounting the containing dependency directory also gives pip its output
    # wheelhouse through the same host mount.
    staged_requirements = dependencies_dir / "requirements.in"
    staged_requirements.write_text(requirements_text, encoding="utf-8")
    if wheelhouse_wait_seconds:
        if progress:
            progress({
                "stage": f"{stage_label}/wheelhouse",
                "state": "waiting",
                "message": (
                    f"Wheelhouse directory created; waiting {wheelhouse_wait_seconds} seconds "
                    "before Docker dependency download"
                ),
            })
        time.sleep(wheelhouse_wait_seconds)
    acquisition: dict[str, Any] = {
        "source": "https://pypi.org/simple",
        "requirements": requirements,
        "requirements_file_source": str(requirements_source.resolve()),
        "requirements_file_staged": str(staged_requirements.resolve()),
        "inferred_requirements": inferred_requirements,
        "binary_wheels_only": True,
        "wheelhouse_creation_wait_seconds": wheelhouse_wait_seconds,
        "downloads": [],
    }
    if requirements or inferred_requirements:
        # The base image was inspected before this call and is already local; Docker never pulls it.
        argv = [
            "docker", "run", "--pull=never", "--rm", "--network=bridge", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", f"--pids-limit={config['pids_limit']}",
            f"--memory={config['memory_mb']}m", f"--cpus={config['cpus']}",
            "--tmpfs", f"/tmp:rw,nosuid,size={config['memory_mb']}m",
            "--mount", f"type=bind,src={dependencies_dir.resolve()},dst=/dependencies",
            "--entrypoint=python", config["base_image"], "-m", "pip", "download",
            "--disable-pip-version-check", "--no-input", "--only-binary=:all:",
            "--index-url", "https://pypi.org/simple", "--dest", "/dependencies/wheelhouse",
            "--requirement", "/dependencies/requirements.in", *inferred_requirements,
        ]
        download = _run_process(argv, config["timeout_seconds"])
        acquisition["download_command"] = argv
        acquisition["download_result"] = download
        if download["returncode"] != 0:
            _write_json(output_dir / "dependencies" / "acquisition.json", acquisition)
            raise PackageVerificationError(
                "Setup/environment error: dependency download failed; check exact version pins, Python/platform compatibility, and available wheels",
                {"dependency_acquisition": acquisition},
            )
    wheels = sorted(wheelhouse.glob("*.whl"))
    package_versions: dict[str, tuple[str, str]] = {}
    for wheel in wheels:
        name, version = _wheel_metadata(wheel)
        normalized = re.sub(r"[-_.]+", "-", name).casefold()
        if normalized in package_versions and package_versions[normalized][0] != version:
            raise ValueError(f"dependency acquisition produced conflicting versions of {name}")
        package_versions[normalized] = (version, _sha256_file(wheel))
        acquisition["downloads"].append({
            "filename": wheel.name,
            "name": name,
            "version": version,
            "sha256": _sha256_file(wheel),
            "size_bytes": wheel.stat().st_size,
        })
    if (requirements or inferred_requirements) and not wheels:
        raise PackageVerificationError("dependency download reported success but produced no wheels")
    lock_lines = [
        f"{name}=={version} --hash=sha256:{digest}"
        for name, (version, digest) in sorted(package_versions.items())
    ]
    lock_path = output_dir / "dependencies" / "requirements.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text("\n".join(lock_lines) + ("\n" if lock_lines else ""), encoding="utf-8")
    acquisition["locked_packages"] = [
        {"name": name, "version": version, "sha256": digest}
        for name, (version, digest) in sorted(package_versions.items())
    ]
    acquisition["lockfile"] = str(lock_path.resolve())
    acquisition["lockfile_sha256"] = _sha256_file(lock_path)
    _write_json(output_dir / "dependencies" / "acquisition.json", acquisition)
    return acquisition


def _build_runtime_image(
    package_dir: Path,
    output_dir: Path,
    config: dict[str, Any],
    task_id: str,
    package_hash: str,
    repair_attempt: int,
    inferred_requirements: list[str],
    *,
    wheelhouse_wait_seconds: int = 0,
    progress: Callable[[dict[str, Any]], None] | None = None,
    stage_label: str = "H",
) -> dict[str, Any]:
    base_inspect = _run_process(["docker", "image", "inspect", "--format={{.Id}}", config["base_image"]], 30)
    base_pull: dict[str, Any] | None = None
    if base_inspect["returncode"] != 0:
        base_pull = _run_process(["docker", "pull", config["base_image"]], config["build_timeout_seconds"])
        if base_pull["returncode"] != 0:
            raise PackageVerificationError(
                f"could not download base image {config['base_image']!r}",
                {"base_image_check": base_inspect, "base_image_pull": base_pull},
            )
        base_inspect = _run_process(["docker", "image", "inspect", "--format={{.Id}}", config["base_image"]], 30)
        if base_inspect["returncode"] != 0:
            raise PackageVerificationError(
                "base image pull succeeded but the image could not be inspected",
                {"base_image_check": base_inspect, "base_image_pull": base_pull},
            )
    base_image_id = base_inspect["stdout"].strip()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", base_image_id):
        raise PackageVerificationError("Docker returned an invalid base image ID")
    base_alias = f"taskforge/base:{base_image_id[7:19]}"
    tag_result = _run_process(["docker", "image", "tag", base_image_id, base_alias], 30)
    if tag_result["returncode"] != 0:
        raise PackageVerificationError("could not pin the local base image by immutable image ID")

    planned = config.get("planned_solver_dependencies")
    runtime_base = base_alias
    system_build = None
    if planned and planned["apt"]:
        # Acquire system packages while building a base layer. The subsequent
        # wheel installation and all task executions remain offline.
        system_context = output_dir / "system-base"
        system_context.mkdir(parents=True, exist_ok=True)
        system_dockerfile = (
            f"FROM {base_alias}\n"
            "RUN apt-get update && apt-get install -y --no-install-recommends "
            + " ".join(planned["apt"])
            + " && rm -rf /var/lib/apt/lists/*\n"
        )
        (system_context / "Dockerfile").write_text(system_dockerfile, encoding="utf-8")
        digest = hashlib.sha256(system_dockerfile.encode()).hexdigest()[:24]
        runtime_base = f"taskforge/solver-system:{digest}"
        system_build = _run_process(
            ["docker", "build", "--tag", runtime_base, str(system_context.resolve())],
            config["build_timeout_seconds"],
        )
        if system_build["returncode"] != 0:
            raise PackageVerificationError(
                "Setup/environment error: solver OS package installation failed",
                {"system_base_build": system_build, "system_packages": planned["apt"]},
            )

    try:
        acquisition = _acquire_wheels(
            package_dir,
            {**config, "base_image": base_alias},
            output_dir,
            inferred_requirements,
            wheelhouse_wait_seconds=wheelhouse_wait_seconds,
            progress=progress,
            stage_label=stage_label,
        )
    except PackageVerificationError as exc:
        exc.details.setdefault("base_image_id", base_image_id)
        exc.details.setdefault("base_image_pull", base_pull)
        raise
    context = output_dir / "dependencies"
    wheelhouse = context / "wheelhouse"
    wheelhouse.mkdir(parents=True, exist_ok=True)
    if not any(wheelhouse.glob("*.whl")):
        (wheelhouse / ".keep").write_text("", encoding="utf-8")
    lock_path = context / "requirements.lock"
    dockerfile = (
        f"FROM {runtime_base}\n"
        "ENTRYPOINT []\n"
        "COPY wheelhouse/ /opt/taskforge-wheelhouse/\n"
        "COPY requirements.lock /opt/taskforge-requirements.lock\n"
        "RUN if [ -s /opt/taskforge-requirements.lock ]; then "
        "python -m pip install --disable-pip-version-check --no-input --no-index "
        "--find-links=/opt/taskforge-wheelhouse --require-hashes "
        "-r /opt/taskforge-requirements.lock; fi && "
        "rm -rf /opt/taskforge-wheelhouse /opt/taskforge-requirements.lock\n"
    )
    (context / "Dockerfile").write_text(dockerfile, encoding="utf-8")
    runtime_tag = f"taskforge/{task_id}-stage-i:{package_hash[:8]}-r{repair_attempt}"
    build_command = [
        "docker", "build", "--no-cache", "--pull=false", "--network=none",
        "--tag", runtime_tag, str(context.resolve()),
    ]
    build_result = _run_process(build_command, config["build_timeout_seconds"])
    result: dict[str, Any] = {
        "base_image_reference": config["base_image"],
        "base_image_pull": base_pull,
        "base_image_id": base_image_id,
        "base_image_alias": base_alias,
        "system_base_image": runtime_base,
        "system_base_build": system_build,
        "planned_solver_dependencies": planned,
        "dependency_acquisition": acquisition,
        "dockerfile_path": str((context / "Dockerfile").resolve()),
        "dockerfile": dockerfile,
        "repair_attempt": repair_attempt,
        "inferred_requirements": inferred_requirements,
        "offline_build_command": build_command,
        "offline_build_result": build_result,
        "build_context_sha256": _hash_tree(context),
    }
    if build_result["returncode"] != 0:
        raise PackageVerificationError("offline task runtime image build failed", result)
    inspect = _run_process(["docker", "image", "inspect", runtime_tag], 30)
    result["runtime_inspect"] = inspect
    if inspect["returncode"] != 0:
        raise PackageVerificationError("built task runtime image could not be inspected", {**result, "runtime_inspect": inspect})
    image_data = json.loads(inspect["stdout"])
    image_id = image_data[0]["Id"]
    if planned:
        packages = [p.split("=", 1)[0] for p in planned["apt"]]
        check = (
            "import importlib, importlib.metadata, json, shutil, subprocess; "
            f"modules={planned['imports']!r}; commands={planned['executables']!r}; "
            f"distributions={planned['distributions']!r}; packages={packages!r}; "
            "[importlib.import_module(m) for m in modules]; "
            "assert all(shutil.which(c) for c in commands), 'missing executable'; "
            "assert all(importlib.metadata.version(d.split('==')[0]) == d.split('==')[1] "
            "for d in distributions), 'Python distribution version mismatch'; "
            "print(json.dumps({'installed_os_packages': subprocess.check_output("
            "['dpkg-query', '-W', '-f=${Package}=${Version}\\n', *packages], text=True).splitlines() "
            "if packages else []}))"
        )
        capability_check = _run_process(
            ["docker", "run", "--rm", "--network=none", "--entrypoint=python", image_id, "-c", check],
            config["timeout_seconds"],
        )
        result["solver_capability_check"] = capability_check
        if capability_check["returncode"] != 0:
            raise PackageVerificationError("solver dependency capability check failed", result)
    result["runtime_image"] = {
        "tag": runtime_tag,
        "image_id": image_id,
        "size_bytes": image_data[0].get("Size"),
    }
    config["docker_image"] = runtime_tag
    return result


def _export_runtime_image(runtime_tag: str, output_dir: Path, timeout: int) -> dict[str, Any]:
    archive_path = output_dir / "runtime-image.tar"
    command = ["docker", "image", "save", "--output", str(archive_path.resolve()), runtime_tag]
    result = _run_process(command, timeout)
    export = {"command": command, **result}
    if result["returncode"] != 0:
        raise PackageVerificationError("pinned runtime image export failed", {"image_export": export})
    export.update({
        "archive": str(archive_path.resolve()),
        "archive_size_bytes": archive_path.stat().st_size,
        "archive_sha256": _sha256_file(archive_path),
    })
    return export


def _copy_workspace(source: Path, target: Path) -> None:
    shutil.copytree(source, target, symlinks=True)
    for path in target.rglob("*"):
        relative = path.relative_to(target).as_posix()
        if path.is_symlink() and not (relative == "repository" or relative.startswith("repository/")):
            raise ValueError(f"workspace contains a symlink: {path.relative_to(target)}")
    repository_root = target / "repository"
    if repository_root.is_symlink():
        raise ValueError("workspace repository root must not be a symlink")
    if repository_root.exists():
        repository_tree_manifest(repository_root)


def _apply_solution_fixtures(package_dir: Path, workspace: Path, fixtures: dict[str, str]) -> None:
    solutions_root = (package_dir / "solutions").resolve()
    for relative, source in fixtures.items():
        source_path = (solutions_root / _safe_relative_path(source)).resolve()
        if not source_path.is_relative_to(solutions_root) or not source_path.is_file():
            raise ValueError(f"negative-case fixture source is missing or unsafe: {source!r}")
        target = workspace.joinpath(*_safe_relative_path(relative).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_path, target)


def run_package_verification(stage_h_output: Path, output_dir: Path | None = None,
                             progress: Callable[[dict[str, Any]], None] | None = None,
                             *, require_verified_status: bool = False,
                             stage_label: str = "H",
                             wheelhouse_wait_seconds: int = 0) -> Path:
    """Verify one task package; preserve it and write an auditable verification report."""
    package_dir = stage_h_output / "task-package"
    output_dir = output_dir or (stage_h_output / "verification")
    if output_dir.exists():
        raise FileExistsError(f"{stage_label} verification output already exists: {output_dir}")
    report: dict[str, Any] = {
        "stage": stage_label,
        "started_at_utc": datetime.now(timezone.utc).isoformat(),
        "stage_h_output": str(stage_h_output.resolve()),
        "package": str(package_dir.resolve()),
        "status": "failed",
        "useable": False,
        "checks": [],
        "wheelhouse_creation_wait_seconds": wheelhouse_wait_seconds,
    }
    output_dir.mkdir(parents=True)
    try:
        if progress:
            progress({"stage": stage_label, "state": "working", "message": f"validating task package and Stage {stage_label} manifest"})
        status_path = stage_h_output / "status.json"
        status = json.loads(status_path.read_text(encoding="utf-8"))
        allowed_statuses = {"implementation_useable", "implementation_verified"} if require_verified_status else {
            "implementation_generated_unverified", "implementation_verifying", "implementation_repairing",
            "implementation_useable", "implementation_verified",
        }
        if status.get("status") not in allowed_statuses:
            raise ValueError(f"package verification requires status in {sorted(allowed_statuses)}")
        report["stage_h_validation"] = {
            "passed": status.get("stage_h_validation_passed", True),
            "remaining_errors": status.get("stage_h_validation_errors", []),
            "note": "These Stage H static findings are included in the read-only runtime verification report.",
        }
        preflight_errors = validate_package_layout(package_dir, ROLE_DIRS)
        config = None
        try:
            config = _load_manifest(package_dir)
        except PackageContractError as exc:
            preflight_errors.extend(exc.errors)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            preflight_errors.append(f"could not read Stage I manifest or dependency file: {type(exc).__name__}: {exc}")
        if preflight_errors:
            raise PackageContractError(list(dict.fromkeys(preflight_errors)))
        assert config is not None
        report["manifest_sha256"] = hashlib.sha256(
            (package_dir / "authoring" / "verification.json").read_bytes()
        ).hexdigest()
        report["package_tree_sha256"] = _hash_tree(package_dir)
        report["possible_private_file_overlaps"] = _private_file_overlap(package_dir)
        task_manifest = json.loads((package_dir / "manifest.json").read_text(encoding="utf-8"))
        task_id = task_manifest.get("task_id") if isinstance(task_manifest, dict) else None
        if not isinstance(task_id, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", task_id):
            raise ValueError("task-package/manifest.json must contain a lowercase kebab-case task_id")
        report["sandbox_policy"] = {
            "base_image": config["base_image"],
            "base_image_network": "Docker registry only if the base image is missing locally",
            "dependency_download_network": "PyPI from a separate binary-wheel acquisition container",
            "system_package_network": "Debian package repositories during the system-base image build when OS packages are declared",
            "task_execution_network": "disabled",
            "memory_mb": config["memory_mb"],
            "cpus": config["cpus"],
            "pids_limit": config["pids_limit"],
            "timeout_seconds": config["timeout_seconds"],
            "build_timeout_seconds": config["build_timeout_seconds"],
        }
        report["security_review"] = {
            "status": "pending_human_review",
            "automated_guards": [
                "solution and reference commands run without the grader mount",
                "grader commands receive the workspace read-only",
                "all task commands run with networking disabled and configured resource limits",
            ],
            "limitation": "Black-box tests and mount separation cannot prove that grader source contains no leaked answers or rewards shortcuts; inspect grader and task data during triage.",
        }
        if shutil.which("docker") is None:
            raise PackageVerificationError("Docker is required; Package verification has no local execution fallback")
        original_workspace = package_dir / "workspace"
        reference_case = {
            "name": "reference",
            "command": config["reference_solution_command"],
            "expected_pass": True,
            "reference": True,
        }
        reference_attempts: list[dict[str, Any]] = []
        image_build_attempts: list[dict[str, Any]] = []
        repository = original_workspace / "repository"
        inferred_requirements = []
        manifest_path = package_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
        if "environment_plan" in manifest:
            plans = parse_environment_plan(manifest["environment_plan"])
            config["planned_solver_dependencies"] = plans["solver"]
            inferred_requirements = plans["solver"]["pip"]
            if manifest.get("legacy_dependency_inference"):
                inferred_requirements = [*repository_requirements(repository), *inferred_requirements]
                profile = task_authoring_profile(manifest.get("source_repository"), manifest.get("history_plan"))
                if profile.get("include_git_history") or profile.get("system_packages"):
                    config["base_image"] = prepare_authoring_image(profile, repository)
        else:
            # Older packages predate scoped dependency declarations.
            inferred_requirements = repository_requirements(repository)
            profile = task_authoring_profile(manifest.get("source_repository"), manifest.get("history_plan"))
            if profile.get("include_git_history") or profile.get("system_packages"):
                config["base_image"] = prepare_authoring_image(profile, repository)
        reference_ran = False
        with tempfile.TemporaryDirectory(prefix="taskforge-stage-i-") as temp:
            temp_root = Path(temp)
            for repair_attempt in range(1):
                if progress:
                    progress({"stage": stage_label, "state": "working", "message": f"building offline runtime image (image attempt {repair_attempt + 1}/3)"})
                attempt_output = output_dir / f"image-attempt-{repair_attempt}"
                attempt_output.mkdir(parents=True, exist_ok=True)
                try:
                    image_build = _build_runtime_image(
                        package_dir,
                        attempt_output,
                        config,
                        task_id,
                        report["package_tree_sha256"],
                        repair_attempt,
                        inferred_requirements,
                        wheelhouse_wait_seconds=wheelhouse_wait_seconds,
                        progress=progress,
                        stage_label=stage_label,
                    )
                except InfrastructureError:
                    raise
                except PackageVerificationError as exc:
                    image_build_attempts.append({
                        "repair_attempt": repair_attempt,
                        "passed": False,
                        "error": str(exc),
                        **exc.details,
                    })
                    break
                except Exception as exc:
                    image_build_attempts.append({
                        "repair_attempt": repair_attempt,
                        "passed": False,
                        "error": f"{type(exc).__name__}: {exc}",
                    })
                    break
                image_build_attempts.append({"repair_attempt": repair_attempt, "passed": True, **image_build})
                config["docker_image"] = image_build["runtime_image"]["tag"]
                if progress:
                    progress({"stage": stage_label, "state": "working", "message": "runtime image built; running the reference solution and grader"})
                config["reference_log_dir"] = str(attempt_output / "reference-logs")
                reference_result = _run_case(
                    package_dir,
                    original_workspace,
                    temp_root,
                    config,
                    {**reference_case, "name": f"reference-attempt-{repair_attempt}"},
                )
                config.pop("reference_log_dir", None)
                reference_attempts.append({
                    "repair_attempt": repair_attempt,
                    "image_id": image_build["runtime_image"]["image_id"],
                    "result": reference_result,
                })
                if reference_result.get("solution_ran"):
                    reference_ran = True
                    reference_case = reference_result
                    image_build_attempts[-1]["reference_ran"] = True
                    image_build_attempts[-1]["reference_grader_passed"] = reference_result.get("grader_passed_reference")
                    break
                image_build_attempts[-1]["reference_ran"] = False
                image_build_attempts[-1]["repair_decision"] = (
                    "runtime image repair requires a new Stage H generation pass; "
                    "the read-only verifier does not call an external model"
                )
                break

            report["image_build_attempts"] = image_build_attempts
            report["reference_gate"] = {
                "verification_gate_open": reference_ran,
                "reference_command_succeeded": bool(reference_case.get("solution_ran")) if reference_case else False,
                "remaining_checks_continued": reference_ran,
                "grader_passed": reference_case.get("grader_passed_reference") if reference_case else None,
                "repair_attempts_allowed": 0,
                "image_repair_attempts_applied": sum(
                    1 for item in image_build_attempts if item.get("repair_decision") == "rebuild image with the validated environment changes"
                ),
                "attempts": reference_attempts,
                "automatically_added_dependencies": inferred_requirements,
                "final_base_image": config["base_image"],
            }
            if reference_ran:
                report["image_build"] = image_build_attempts[-1]
                try:
                    if progress:
                        progress({"stage": stage_label, "state": "working", "message": f"exporting the verified runtime image for Stage {stage_label}"})
                    report["image_export"] = _export_runtime_image(
                        config["docker_image"], output_dir, config["build_timeout_seconds"]
                    )
                except PackageVerificationError as exc:
                    report["image_export"] = exc.details
                    raise
                final_image = image_build_attempts[-1]["runtime_image"]
                final_image["archive"] = report["image_export"]["archive"]
                final_image["archive_size_bytes"] = report["image_export"]["archive_size_bytes"]
                final_image["archive_sha256"] = report["image_export"]["archive_sha256"]
                run_results: list[dict[str, Any]] = [reference_case]
                cases: list[dict[str, Any]] = [
                    {"name": "untouched", "command": None, "expected_pass": False},
                    *({
                        "name": x["name"], "command": x["command"], "expected_pass": True,
                        "solution_file": x["solution_file"],
                    } for x in config["alternate_solutions"]),
                    *({
                        "name": x["name"], "command": None, "expected_pass": False,
                        "fixtures": x["fixtures"],
                        "setup_command": x.get("setup_command"),
                        "grader_command": x.get("grader_command"),
                        "expected_failed_checks": x["expected_failed_checks"],
                    } for x in config["negative_cases"]),
                ]
                for case in cases:
                    if progress:
                        progress({"stage": stage_label, "state": "working", "message": f"running artifact check: {case['name']}"})
                    run_results.append(_run_case(package_dir, original_workspace, temp_root, config, case))
                # Replay only after the reference gate has succeeded.
                if progress:
                    progress({"stage": stage_label, "state": "working", "message": "replaying the reference solution for determinism"})
                replay_case = _run_case(
                    package_dir,
                    original_workspace,
                    temp_root,
                    config,
                    {
                        "name": "reference-replay",
                        "command": config["reference_solution_command"],
                        "expected_pass": True,
                        "reference": True,
                    },
                )
                reference_grade = next(
                    (step.get("grader_result") for step in reference_case.get("steps", []) if step.get("label", "").startswith("grade:")),
                    None,
                )
                replay_grade = next(
                    (step.get("grader_result") for step in replay_case.get("steps", []) if step.get("label", "").startswith("grade:")),
                    None,
                )
                workspace_replay_matches = reference_case.get("workspace_sha256") == replay_case.get("workspace_sha256")
                grader_replay_matches = reference_grade == replay_grade
                report["replay"] = {
                    "result": replay_case,
                    "workspace_matches_first_reference": workspace_replay_matches,
                    "grader_result_matches_first_reference": grader_replay_matches,
                    "passed": bool(replay_case.get("solution_ran") and workspace_replay_matches and grader_replay_matches),
                }
                report["checks"] = run_results
            else:
                if image_build_attempts:
                    report["image_build"] = image_build_attempts[-1]
                report["image_build_attempts"] = image_build_attempts
                report["checks"] = []
                report["replay"] = {
                    "passed": False,
                    "skipped": True,
                    "reason": "the reference command could not be verified in a runnable image; see recorded image and repair attempts",
                }
        all_cases_pass = reference_ran and all(item["passed"] for item in report["checks"])
        report["automated_status"] = "passed" if all_cases_pass and report["replay"]["passed"] else "failed"
        report["useable"] = report["automated_status"] == "passed"
        report["status"] = "needs_human_review" if report["automated_status"] == "passed" else "failed"
        report["candidate_disposition"] = "eligible_for_human_review" if report["automated_status"] == "passed" else "repair_required"
        report["domain_review"] = {
            "status": "pending",
            "note": "Automated Stage I checks cannot establish domain correctness or identifiability where expert judgment is required.",
        }
        report["summary"] = (
            "Package is useable after automated checks; benchmark validity and difficulty remain unassessed."
            if report["automated_status"] == "passed"
            else "One or more automated verification checks failed; triage should review the recorded artifacts."
        )
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, InfrastructureError):
            report["status"] = "infrastructure_error"
            report["automated_status"] = "infrastructure_error"
            report["infrastructure_error"] = exc.diagnostic
        if isinstance(exc, PackageContractError):
            report["preflight_errors"] = exc.errors
        report["summary"] = "Stage I could not complete verification; triage should review the recorded artifacts."
    report["completed_at_utc"] = datetime.now(timezone.utc).isoformat()
    _write_json(output_dir / "report.json", report)
    _write_json(output_dir / "status.json", {
        "status": report["status"],
        "automated_status": report.get("automated_status", "not_completed"),
        "useable": report["useable"],
        "report": str((output_dir / "report.json").resolve()),
        "next_step": "triage",
        "completed_at_utc": report["completed_at_utc"],
    })
    (output_dir / "report.md").write_text(_render_report(report), encoding="utf-8")
    if progress:
        progress({"stage": stage_label, "state": "completed" if report["status"] == "needs_human_review" else "failed",
                  "message": report.get("summary", f"Stage {stage_label} finished"), "artifact": str(output_dir / "report.json")})
    return output_dir / "report.json"


def _render_report(report: dict[str, Any]) -> str:
    lines = [
        f"# Stage {report.get('stage', 'H')} verification report",
        "",
        f"- Status: `{report.get('status')}`",
        f"- Automated status: `{report.get('automated_status', 'not completed')}`",
        f"- Useable: `{report.get('useable', False)}`",
        f"- Package: `{report.get('package')}`",
        f"- Summary: {report.get('summary', report.get('error', 'No summary'))}",
        "",
        "## Check results",
        "",
    ]
    image_build = report.get("image_build")
    if image_build:
        lines.extend(["## Environment image build", ""])
        if image_build.get("base_image_reference"):
            lines.append(f"- Base image: `{image_build['base_image_reference']}` ({image_build.get('base_image_id', 'ID unavailable')})")
        acquisition = image_build.get("dependency_acquisition", {})
        if acquisition:
            lines.append(f"- Direct dependency pins: `{json.dumps(acquisition.get('requirements', []), ensure_ascii=False)}`")
            lines.append(f"- Downloaded binary wheels: {len(acquisition.get('downloads', []))}")
            if acquisition.get("lockfile_sha256"):
                lines.append(f"- Generated lockfile SHA-256: `{acquisition['lockfile_sha256']}`")
            download_result = acquisition.get("download_result")
            if download_result:
                lines.append(f"- Dependency download exit: `{download_result.get('returncode')}`; duration: {download_result.get('duration_seconds', 0)} seconds")
        if image_build.get("offline_build_command"):
            lines.append(f"- Offline image build command: `{json.dumps(image_build['offline_build_command'], ensure_ascii=False)}`")
            build_result = image_build.get("offline_build_result", {})
            lines.append(f"- Image build exit: `{build_result.get('returncode')}`; duration: {build_result.get('duration_seconds', 0)} seconds")
        runtime = image_build.get("runtime_image")
        if runtime:
            lines.append(f"- Runtime image ID: `{runtime.get('image_id')}`")
            lines.append(f"- Exported image archive: `{runtime.get('archive')}` ({runtime.get('archive_size_bytes')} bytes; SHA-256 `{runtime.get('archive_sha256')}`)")
        lines.append("")
        for key in ("dependency_acquisition", "offline_build_result", "export_result"):
            detail = acquisition.get("download_result") if key == "dependency_acquisition" else image_build.get(key)
            if detail and (detail.get("stdout") or detail.get("stderr")):
                lines.extend([f"### {key.replace('_', ' ').title()}", ""])
                if detail.get("stdout"):
                    lines.extend(["stdout:", "```text", detail["stdout"], "```"])
                if detail.get("stderr"):
                    lines.extend(["stderr:", "```text", detail["stderr"], "```"])
    for case in report.get("checks", []):
        lines.append(f"### {case['name']}: {'PASS' if case.get('passed') else 'FAIL'}")
        if case.get("error"):
            lines.append(f"\n{case['error']}")
        for step in case.get("steps", []):
            lines.extend([
                f"\n#### {step.get('label', 'step')}",
                f"\n- Command: `{json.dumps(step.get('command', []), ensure_ascii=False)}`",
                f"- Exit: `{step.get('returncode')}`; timed out: `{step.get('timed_out', False)}`",
                f"- Duration: {step.get('duration_seconds', 0)} seconds",
            ])
            if step.get("grader_protocol_error"):
                lines.append(f"- Grader protocol error: {step['grader_protocol_error']}")
            lines.extend(["\nstdout:\n", "```text", step.get("stdout", ""), "```", "\nstderr:\n", "```text", step.get("stderr", ""), "```"])
    if report.get("replay"):
        lines.extend(["", "## Reset and replay", "", json.dumps(report["replay"], indent=2, ensure_ascii=False)])
    if report.get("reference_gate"):
        lines.extend(["", "## Reference environment gate", "", json.dumps(report["reference_gate"], indent=2, ensure_ascii=False)])
    if report.get("error"):
        lines.extend(["", "## Error", "", report["error"]])
    return "\n".join(lines) + "\n"
