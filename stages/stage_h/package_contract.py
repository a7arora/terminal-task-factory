"""Shared static checks for Stage H packages and their runtime verification manifest."""
from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any, Mapping

from infra.repository_source import RepositorySourceError, repository_tree_manifest


_BASE_IMAGE_RE = re.compile(r"python:\d+\.\d+(?:\.\d+)?(?:-[a-zA-Z0-9.-]+)?(?:@sha256:[0-9a-f]{64})?")
_REQUIREMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*==[A-Za-z0-9][A-Za-z0-9.+!_-]*$")
_CASE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
_PATH_SUFFIXES = (".py", ".sh", ".json", ".txt", ".csv", ".tsv", ".db", ".sqlite", ".sql", ".toml", ".yaml", ".yml", ".xml", ".in", ".lock")


class PackageContractError(ValueError):
    """All deterministic manifest findings, retained as structured data."""

    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("package preflight failed:\n" + "\n".join(f"- {error}" for error in errors))


def validate_package_layout(package_root: Any, role_dirs: Mapping[str, str]) -> list[str]:
    errors: list[str] = []
    for role, relative_root in role_dirs.items():
        if not (package_root / relative_root).is_dir():
            errors.append(f"package is missing required {role} role directory: {relative_root}")
    if package_root.exists():
        for path in package_root.rglob("*"):
            if path.is_symlink():
                relative = path.relative_to(package_root).as_posix()
                if not (relative == "workspace/repository" or relative.startswith("workspace/repository/")):
                    errors.append(f"package contains a symlink outside the pinned repository: {relative}")
        repository_root = package_root / "workspace" / "repository"
        if repository_root.is_symlink():
            errors.append("pinned repository root must not be a symlink")
        elif repository_root.exists():
            try:
                repository_tree_manifest(repository_root)
            except (OSError, RepositorySourceError, ValueError) as exc:
                errors.append(f"pinned repository source is invalid: {exc}")
    return errors


def _safe_relative_path(value: Any) -> str | None:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        return None
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        return None
    return path.as_posix()


def _validate_command(value: Any, label: str, errors: list[str], *, allow_empty: bool = False) -> list[str] | None:
    if allow_empty and value == []:
        return []
    if not isinstance(value, list) or not value or any(not isinstance(item, str) or not item for item in value):
        errors.append(f"authoring/verification.json {label} must be a non-empty argv array of strings")
        return None
    return value


def _path_candidates(command: list[str]) -> list[str]:
    """Return obvious path arguments while ignoring flags and PATH executables."""
    candidates: list[str] = []
    expect_path = False
    skip_next = False
    for index, arg in enumerate(command):
        if skip_next:
            skip_next = False
            continue
        if arg in {"-c", "-lc", "-m"}:
            # Module names and inline snippets are not filesystem paths.
            skip_next = True
            continue
        if arg in {"-r", "--requirement", "--file"}:
            expect_path = True
            continue
        if arg.startswith("-"):
            continue
        if expect_path:
            candidates.append(arg)
            expect_path = False
            continue
        if arg.startswith("/") or "/" in arg or arg.startswith(".") or arg.lower().endswith(_PATH_SUFFIXES):
            candidates.append(arg)
    return candidates


def _check_command_paths(
    command: list[str] | None,
    label: str,
    *,
    workspace_files: set[str],
    mounted_files: Mapping[str, set[str]],
    errors: list[str],
) -> None:
    if command is None:
        return
    mount_roots = {"/workspace": workspace_files, **mounted_files}
    for raw in _path_candidates(command):
        matched = False
        for mount, files in mount_roots.items():
            prefix = mount + "/"
            if raw.startswith(prefix):
                relative = _safe_relative_path(raw[len(prefix):])
                # Commands commonly receive directory arguments (for example,
                # --heldout-dir /grader/heldout). role_files contains files,
                # so a directory exists when it is an ancestor of any listed
                # file in that mount.
                exists = relative is not None and (
                    relative in files
                    or any(path.startswith(relative + "/") for path in files)
                )
                if not exists:
                    errors.append(f"authoring/verification.json {label} references missing mounted path {raw!r} under {mount}")
                matched = True
                break
            if raw == mount:
                matched = True
                break
        if raw.startswith("/") and not matched:
            errors.append(f"authoring/verification.json {label} references unmounted path {raw!r}")
        elif not raw.startswith("/") and not matched:
            relative = _safe_relative_path(raw)
            if relative is None or relative not in workspace_files:
                errors.append(f"authoring/verification.json {label} references missing workspace file {raw!r}")


def validate_task_runtime_manifest(
    value: Any,
    requirements_files: Mapping[str, str],
    *,
    role_files: Mapping[str, set[str]] | None = None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Validate manifest schema and resolve commands against actual container mounts.

    ``role_files`` is keyed by package role. ``solutions`` contains paths relative
    to the private solutions/ root, while ``solver_visible`` is relative to
    workspace/. Values under ``requirements_files`` are relative to
    authoring/image/ and are consumed by the host-side image builder.
    """
    errors: list[str] = []
    role_files = role_files or {}
    if not isinstance(value, dict):
        return None, ["authoring/verification.json must contain a JSON object"]

    config = dict(value)
    if not isinstance(value.get("version"), int) or isinstance(value.get("version"), bool) or value["version"] != 1:
        errors.append("authoring/verification.json must be an object with integer version 1")
    base_image = value.get("base_image")
    if not isinstance(base_image, str) or not _BASE_IMAGE_RE.fullmatch(base_image):
        errors.append("authoring/verification.json base_image must be a tagged or digest-pinned official Python image")

    req_path = _safe_relative_path(value.get("requirements_file", "requirements.in"))
    if req_path is None:
        errors.append("authoring/verification.json requirements_file must be a safe path relative to authoring/image")
        req_path = "requirements.in"
    config["requirements_file"] = req_path
    requirements_text = requirements_files.get(req_path)
    if requirements_text is None:
        errors.append(f"dependency list is missing: authoring/image/{req_path}")
    else:
        for line_no, line in enumerate(requirements_text.splitlines(), 1):
            line = line.strip()
            if line and not line.startswith("#") and not _REQUIREMENT_RE.fullmatch(line):
                errors.append(f"authoring/image/{req_path}:{line_no} must pin one package as name==exact-version")

    for key, low, high in (("build_timeout_seconds", 1, 14400), ("timeout_seconds", 1, 7200),
                           ("memory_mb", 512, 32768), ("pids_limit", 32, 2048)):
        number = value.get(key, {"build_timeout_seconds": 3600, "timeout_seconds": 1800,
                                 "memory_mb": 4096, "pids_limit": 256}[key])
        if not isinstance(number, int) or isinstance(number, bool) or not low <= number <= high:
            errors.append(f"authoring/verification.json {key} must be an integer from {low} to {high}")
        else:
            config[key] = number
    cpus = value.get("cpus", 2)
    if not isinstance(cpus, (int, float)) or isinstance(cpus, bool) or not 0.5 <= cpus <= 8:
        errors.append("authoring/verification.json cpus must be between 0.5 and 8")
    else:
        config["cpus"] = cpus

    build = _validate_command(value.get("build_command"), "build_command", errors, allow_empty=True)
    reference = _validate_command(value.get("reference_solution_command"), "reference_solution_command", errors)
    grader = _validate_command(value.get("grader_command"), "grader_command", errors)
    config.update(build_command=build, reference_solution_command=reference, grader_command=grader)
    workspace_base = set(role_files.get("solver_visible", set()))
    solutions = set(role_files.get("solutions", set()))
    reference_files = {path[len("reference/"):] for path in solutions if path.startswith("reference/")}
    grader_files = set(role_files.get("grader", set()))
    _check_command_paths(build, "build_command", workspace_files=workspace_base,
                         mounted_files={}, errors=errors)
    _check_command_paths(reference, "reference_solution_command", workspace_files=workspace_base,
                         mounted_files={"/reference": reference_files}, errors=errors)
    _check_command_paths(grader, "grader_command", workspace_files=workspace_base,
                         mounted_files={"/grader": grader_files}, errors=errors)

    case_names = {"reference", "untouched", "reference-replay"}
    for group in ("alternate_solutions", "negative_cases"):
        cases = value.get(group)
        if not isinstance(cases, list) or not cases:
            errors.append(f"authoring/verification.json {group} must contain at least one case")
            continue
        for index, case in enumerate(cases):
            label = f"{group}[{index}]"
            if not isinstance(case, dict):
                errors.append(f"authoring/verification.json {label} must be an object")
                continue
            name = case.get("name")
            if not isinstance(name, str) or not _CASE_NAME_RE.fullmatch(name) or ".." in name or name in case_names:
                errors.append(f"authoring/verification.json {label} needs a unique safe name")
            else:
                case_names.add(name)

            case_workspace_files = set(workspace_base)
            if group == "alternate_solutions":
                solution_file = _safe_relative_path(case.get("solution_file"))
                if solution_file is None or not solution_file.startswith("alternates/"):
                    errors.append(f"authoring/verification.json {label}.solution_file must be relative to solutions/alternates")
                elif solution_file not in solutions:
                    errors.append(f"authoring/verification.json {label}.solution_file does not exist: {solution_file}")
                command = _validate_command(case.get("command"), f"{label}.command", errors)
                _check_command_paths(command, f"{label}.command", workspace_files=case_workspace_files,
                                     mounted_files={"/alternate": {solution_file.split("/", 1)[-1]} if solution_file else set()},
                                     errors=errors)
            else:
                fixtures = case.get("fixtures")
                if not isinstance(fixtures, dict) or not fixtures:
                    errors.append(f"authoring/verification.json {label}.fixtures must map workspace destinations to solutions/negative_cases source files")
                    fixtures = {}
                normalized: dict[str, str] = {}
                for destination, source in fixtures.items():
                    dest = _safe_relative_path(destination)
                    src = _safe_relative_path(source)
                    if dest is None:
                        errors.append(f"authoring/verification.json {label}.fixtures has an unsafe workspace destination {destination!r}")
                    elif src is None or not src.startswith("negative_cases/"):
                        errors.append(f"authoring/verification.json {label}.fixtures[{dest!r}] must point inside solutions/negative_cases")
                    elif src not in solutions:
                        errors.append(f"authoring/verification.json {label}.fixtures[{dest!r}] points to missing solution file {src!r}")
                    else:
                        normalized[dest] = src
                        case_workspace_files.add(dest)
                case["fixtures"] = normalized
                # Negative-case commands are grader invocations, not solution
                # commands. Prefer the explicit field, while accepting the old
                # `command` spelling used by existing generated packages.
                if "grader_command" in case and "command" in case:
                    errors.append(f"authoring/verification.json {label} must use only grader_command (not both grader_command and command)")
                raw_grader_command = case.get("grader_command", case.get("command"))
                if raw_grader_command is not None:
                    grader_command = _validate_command(raw_grader_command, f"{label}.grader_command", errors)
                    case["grader_command"] = grader_command
                    _check_command_paths(
                        grader_command,
                        f"{label}.grader_command",
                        workspace_files=case_workspace_files,
                        mounted_files={"/grader": grader_files},
                        errors=errors,
                    )
                setup = case.get("setup_command")
                if setup is not None:
                    setup = _validate_command(setup, f"{label}.setup_command", errors)
                    case["setup_command"] = setup
                    _check_command_paths(setup, f"{label}.setup_command", workspace_files=case_workspace_files,
                                         mounted_files={}, errors=errors)
                expected = case.get("expected_failed_checks")
                if not isinstance(expected, list) or not expected or any(not isinstance(item, str) or not item.strip() for item in expected):
                    errors.append(f"authoring/verification.json {label}.expected_failed_checks must be a non-empty array of check names")
    return (config if not errors else None), errors
