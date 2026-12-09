"""A/B smoke test for Stage I package bind mounts, without solver refinement.

Example from the project root:
    .venv/bin/python scripts/diagnose_stage_i_snapshot_mounts.py \
        --package "generated_tasks/Science_Chemistry/Stage H/task-package"

By default each repetition uses the production 120-second startup, wheelhouse,
and round-transition waits. One repetition takes about eight minutes. The test
uses a temporary Stage I tree and removes it when finished.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASE = PROJECT_ROOT / "generated_tasks"
DEFAULT_IMAGE = "python:3.12"
MARKER_NAME = ".taskforge_mount_smoke"


def _resolve(path: str, *, base: Path) -> Path:
    value = Path(path).expanduser()
    return value.resolve() if value.is_absolute() else (base / value).resolve()


def _host_state(path: Path) -> dict[str, Any]:
    state: dict[str, Any] = {
        "path": str(path),
        "exists": path.exists(),
        "is_directory": path.is_dir(),
    }
    try:
        stat = path.stat()
    except OSError as exc:
        state["stat_error"] = f"{type(exc).__name__}: {exc}"
    else:
        state["inode"] = stat.st_ino
        state["modified_ns"] = stat.st_mtime_ns
    return state


def _copy_package(source: Path, destination: Path, marker: str) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, destination)
    reference = destination / "solutions" / "reference"
    if not reference.is_dir():
        raise ValueError(f"package has no solutions/reference directory: {reference}")
    (reference / MARKER_NAME).write_text(marker + "\n", encoding="utf-8")
    return destination


def _docker_run(image: str, mounts: list[tuple[Path, str, bool]], code: str) -> dict[str, Any]:
    command = [
        "docker", "run", "--pull=never", "--rm", "--network=none", "--read-only",
        "--tmpfs", "/tmp:rw,nosuid,size=16m",
    ]
    for source, target, read_only in mounts:
        mount = f"type=bind,src={source.resolve()},dst={target}"
        if read_only:
            mount += ",readonly"
        command.extend(["--mount", mount])
    command.extend([image, "python", "-B", "-c", code])
    before = [_host_state(source) for source, _, _ in mounts]
    result = subprocess.run(command, text=True, capture_output=True, check=False)
    data: dict[str, Any] = {
        "returncode": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
    }
    if result.returncode != 0:
        data["bind_sources_before"] = before
        data["bind_sources_after"] = [
            _host_state(source) for source, _, _ in mounts
        ]
    return data


def _check_dependencies(image: str, dependencies: Path, label: str) -> dict[str, Any]:
    code = (
        "from pathlib import Path; "
        "p=Path('/dependencies/requirements.in'); "
        "assert p.is_file() and p.read_text().strip(), 'requirements file missing or empty'; "
        "Path('/dependencies/wheelhouse/container-write-check').write_text('ok'); "
        "print('dependencies mount readable and writable')"
    )
    result = _docker_run(image, [(dependencies, "/dependencies", False)], code)
    passed = result["returncode"] == 0 and (
        dependencies / "wheelhouse" / "container-write-check"
    ).is_file()
    result.update({"label": label, "source": str(dependencies), "passed": passed})
    return result


def _check_reference(image: str, package: Path, marker: str, label: str) -> dict[str, Any]:
    expected = json.dumps(marker + "\n")
    code = (
        "from pathlib import Path; "
        f"expected = {expected}; "
        f"actual = Path('/reference/{MARKER_NAME}').read_text(); "
        "assert actual == expected; "
        "print('reference mount marker matches')"
    )
    reference = package / "solutions" / "reference"
    result = _docker_run(image, [(reference, "/reference", True)], code)
    result.update({"label": label, "source": str(reference), "passed": result["returncode"] == 0})
    return result


def _wait(seconds: int, label: str) -> None:
    print(f"WAIT {seconds}s: {label}", flush=True)
    time.sleep(seconds)


def _prepare_dependencies(stage_i_root: Path, round_number: int, requirements: str) -> Path:
    dependencies = (
        stage_i_root / f"round-{round_number}" / "verification"
        / "image-attempt-0" / "dependencies"
    )
    (dependencies / "wheelhouse").mkdir(parents=True)
    (dependencies / "requirements.in").write_text(requirements, encoding="utf-8")
    return dependencies


def _report(result: dict[str, Any]) -> bool:
    state = "PASS" if result["passed"] else "FAIL"
    print(f"{state} {result['label']}: {result['source']}", flush=True)
    if not result["passed"]:
        print(json.dumps(result, indent=2), flush=True)
    return bool(result["passed"])


def _run_repetition(
    *, package: Path, stage_i_root: Path, image: str,
    wait_seconds: int, repetition: int,
) -> tuple[int, int]:
    # Match a user rerunning Stage I after removing its output: recreate the
    # exact same outer path each repetition.
    if stage_i_root.exists():
        shutil.rmtree(stage_i_root)
    stage_i_root.mkdir(parents=True)
    print(f"\nREPETITION {repetition}: recreated {stage_i_root}", flush=True)

    _wait(wait_seconds, "Stage I startup delay")
    original_package = _copy_package(
        package, stage_i_root / "working-stage-h" / "task-package",
        f"original-round-1-{repetition}",
    )
    frozen_round_1 = _copy_package(
        package, stage_i_root / "round-1" / "working-stage-h" / "task-package",
        f"frozen-round-1-{repetition}",
    )
    requirements_path = package / "authoring" / "image" / "requirements.in"
    if not requirements_path.is_file():
        raise ValueError(f"package has no authoring/image/requirements.in: {requirements_path}")
    dependencies_round_1 = _prepare_dependencies(
        stage_i_root, 1, requirements_path.read_text(encoding="utf-8")
    )
    _wait(wait_seconds, "round 1 wheelhouse creation delay")

    passed = 0
    total = 0
    checks = [
        _check_dependencies(image, dependencies_round_1, "round 1 dependencies"),
        _check_reference(image, original_package, f"original-round-1-{repetition}", "original path, round 1"),
        _check_reference(image, frozen_round_1, f"frozen-round-1-{repetition}", "frozen path, round 1"),
    ]
    for check in checks:
        total += 1
        passed += _report(check)

    # Emulate the post-revision package update. The control arm deletes and
    # recreates the same source path; the treatment arm keeps round 1 and makes
    # a new round-2 snapshot.
    shutil.rmtree(original_package)
    original_round_2 = _copy_package(
        package, original_package, f"original-round-2-{repetition}"
    )
    frozen_round_2 = _copy_package(
        package, stage_i_root / "round-2" / "working-stage-h" / "task-package",
        f"frozen-round-2-{repetition}",
    )
    _wait(wait_seconds, "Stage I round transition delay")
    dependencies_round_2 = _prepare_dependencies(
        stage_i_root, 2, requirements_path.read_text(encoding="utf-8")
    )
    _wait(wait_seconds, "round 2 wheelhouse creation delay")

    checks = [
        _check_dependencies(image, dependencies_round_2, "round 2 dependencies"),
        _check_reference(image, original_round_2, f"original-round-2-{repetition}", "original path after delete/recreate"),
        _check_reference(image, frozen_round_2, f"frozen-round-2-{repetition}", "new frozen snapshot"),
    ]
    for check in checks:
        total += 1
        passed += _report(check)
    return passed, total


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", required=True, help="Stage H task-package directory")
    parser.add_argument("--base", default=str(DEFAULT_BASE), help="existing parent for temporary test files")
    parser.add_argument("--image", default=DEFAULT_IMAGE, help="locally available image with Python 3")
    parser.add_argument("--repetitions", type=int, default=1, help="number of Stage I delete/recreate cycles")
    parser.add_argument(
        "--wait-seconds", type=int, default=120,
        help="wait used for startup, wheelhouse creation, and round transition (default: 120)",
    )
    parser.add_argument("--keep-artifacts", action="store_true", help="keep the temporary smoke-test files")
    args = parser.parse_args()
    if args.repetitions < 1 or args.wait_seconds < 0:
        parser.error("--repetitions must be positive and --wait-seconds cannot be negative")

    package = _resolve(args.package, base=PROJECT_ROOT)
    base = _resolve(args.base, base=PROJECT_ROOT)
    if not (package / "solutions" / "reference").is_dir():
        parser.error(f"package must contain solutions/reference: {package}")
    if not base.is_dir():
        parser.error(f"base must be an existing directory: {base}")
    image_check = subprocess.run(
        ["docker", "image", "inspect", args.image],
        text=True, capture_output=True, check=False,
    )
    if image_check.returncode != 0:
        parser.error(
            f"Docker image {args.image!r} is not available locally; --pull=never is used. "
            f"{image_check.stderr.strip()}"
        )

    temporary_root = Path(tempfile.mkdtemp(prefix=".taskforge-stage-i-mount-smoke-", dir=base))
    stage_i_root = temporary_root / "Stage I"
    print(f"Package: {package}", flush=True)
    print(f"Temporary Stage I path (deleted/recreated each repetition): {stage_i_root}", flush=True)
    print(f"Docker image: {args.image}; repetitions: {args.repetitions}; wait: {args.wait_seconds}s", flush=True)
    passed = 0
    total = 0
    try:
        for repetition in range(1, args.repetitions + 1):
            repetition_passed, repetition_total = _run_repetition(
                package=package, stage_i_root=stage_i_root, image=args.image,
                wait_seconds=args.wait_seconds, repetition=repetition,
            )
            passed += repetition_passed
            total += repetition_total
        print(f"\nRESULT: {passed}/{total} mounts passed", flush=True)
        return 0 if passed == total else 1
    finally:
        if args.keep_artifacts:
            print(f"Kept smoke-test files at {temporary_root}", flush=True)
        else:
            shutil.rmtree(temporary_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
