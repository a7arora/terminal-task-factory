"""Compare Stage H's split dependency mounts with Stage I's parent-folder mount.

This exercises the mount creation and file access only; it does not download
packages or run task commands. Each repetition deletes and recreates the same
temporary Stage I output path. The default run uses two repetitions and the
production 120-second startup and wheelhouse waits.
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


def _resolve(raw: str, *, relative_to: Path) -> Path:
    path = Path(raw).expanduser()
    return path.resolve() if path.is_absolute() else (relative_to / path).resolve()


def _host_state(path: Path) -> dict[str, Any]:
    state: dict[str, Any] = {
        "path": str(path),
        "exists": path.exists(),
        "is_file": path.is_file(),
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


def _mount_check(
    *,
    image: str,
    layout: str,
    requirements_source: Path,
    wheelhouse: Path,
    dependencies: Path,
) -> dict[str, Any]:
    if layout == "stage-h-split":
        mounts = [
            (requirements_source, "/input/requirements.in", True),
            (wheelhouse, "/wheelhouse", False),
        ]
        requirements_target = "/input/requirements.in"
        wheelhouse_target = "/wheelhouse"
    elif layout == "stage-i-parent":
        mounts = [(dependencies, "/dependencies", False)]
        requirements_target = "/dependencies/requirements.in"
        wheelhouse_target = "/dependencies/wheelhouse"
    else:
        raise ValueError(f"unknown dependency mount layout: {layout}")

    code = (
        "from pathlib import Path; "
        f"requirements=Path({json.dumps(requirements_target)}); "
        f"wheelhouse=Path({json.dumps(wheelhouse_target)}); "
        "assert requirements.is_file() and requirements.read_text().strip(), "
        "'requirements file is not readable'; "
        "assert wheelhouse.is_dir(), 'wheelhouse directory is not readable'; "
        " (wheelhouse / 'container-write-check').write_text('ok'); "
        "print('requirements readable; wheelhouse readable and writable')"
    )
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
    passed = result.returncode == 0 and (
        wheelhouse / "container-write-check"
    ).is_file()
    data: dict[str, Any] = {
        "layout": layout,
        "passed": passed,
        "returncode": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "mount_sources": [str(source) for source, _, _ in mounts],
    }
    if not passed:
        data["host_sources_before"] = before
        data["host_sources_after"] = [
            _host_state(source) for source, _, _ in mounts
        ]
    return data


def _wait(seconds: int, message: str) -> None:
    print(f"WAIT {seconds}s: {message}", flush=True)
    time.sleep(seconds)


def _one_repetition(
    *,
    source_package: Path,
    stage_i_root: Path,
    image: str,
    wait_seconds: int,
    repetition: int,
) -> tuple[int, int]:
    if stage_i_root.exists():
        shutil.rmtree(stage_i_root)
    stage_i_root.mkdir(parents=True)
    print(f"\nREPETITION {repetition}: recreated {stage_i_root}", flush=True)

    _wait(wait_seconds, "Stage I startup delay")

    working_package = stage_i_root / "working-stage-h" / "task-package"
    working_package.parent.mkdir(parents=True)
    shutil.copytree(source_package, working_package)
    requirements_source = working_package / "authoring" / "image" / "requirements.in"
    if not requirements_source.is_file():
        raise ValueError(f"package lacks authoring/image/requirements.in: {requirements_source}")

    dependencies = (
        stage_i_root / "round-1" / "verification"
        / "image-attempt-0" / "dependencies"
    )
    wheelhouse = dependencies / "wheelhouse"
    wheelhouse.mkdir(parents=True)
    requirements_text = requirements_source.read_text(encoding="utf-8")
    (dependencies / "requirements.in").write_text(requirements_text, encoding="utf-8")

    _wait(wait_seconds, "wheelhouse creation delay before Docker dependency mount")

    # Alternate which layout runs first so one strategy does not always benefit
    # from being the first access to this exact host path.
    layouts = ["stage-h-split", "stage-i-parent"]
    if repetition % 2 == 0:
        layouts.reverse()

    passed = 0
    total = 0
    for layout in layouts:
        result = _mount_check(
            image=image,
            layout=layout,
            requirements_source=requirements_source,
            wheelhouse=wheelhouse,
            dependencies=dependencies,
        )
        total += 1
        passed += bool(result["passed"])
        print(
            f"{'PASS' if result['passed'] else 'FAIL'} {layout}: "
            f"mounts={result['mount_sources']}",
            flush=True,
        )
        if not result["passed"]:
            print(json.dumps(result, indent=2), flush=True)
    return passed, total


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", required=True, help="Stage H task-package directory")
    parser.add_argument("--base", default=str(DEFAULT_BASE), help="existing parent for temporary test files")
    parser.add_argument("--image", default=DEFAULT_IMAGE, help="locally available image with Python 3")
    parser.add_argument("--repetitions", type=int, default=2, help="delete/recreate cycles (default: 2)")
    parser.add_argument(
        "--wait-seconds", type=int, default=120,
        help="startup and wheelhouse wait (default: 120 seconds)",
    )
    parser.add_argument("--keep-artifacts", action="store_true", help="keep temporary test files")
    args = parser.parse_args()
    if args.repetitions < 1 or args.wait_seconds < 0:
        parser.error("--repetitions must be positive and --wait-seconds cannot be negative")

    source_package = _resolve(args.package, relative_to=PROJECT_ROOT)
    base = _resolve(args.base, relative_to=PROJECT_ROOT)
    if not (source_package / "authoring" / "image" / "requirements.in").is_file():
        parser.error(f"package must contain authoring/image/requirements.in: {source_package}")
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

    temporary_root = Path(tempfile.mkdtemp(prefix=".taskforge-dependency-mount-smoke-", dir=base))
    stage_i_root = temporary_root / "Stage I"
    print(f"Package: {source_package}", flush=True)
    print(f"Same recreated test path: {stage_i_root}", flush=True)
    print(
        f"Image: {args.image}; repetitions: {args.repetitions}; "
        f"startup and wheelhouse waits: {args.wait_seconds}s each",
        flush=True,
    )
    passed = 0
    total = 0
    try:
        for repetition in range(1, args.repetitions + 1):
            repetition_passed, repetition_total = _one_repetition(
                source_package=source_package,
                stage_i_root=stage_i_root,
                image=args.image,
                wait_seconds=args.wait_seconds,
                repetition=repetition,
            )
            passed += repetition_passed
            total += repetition_total
        print(f"\nRESULT: {passed}/{total} dependency mount checks passed", flush=True)
        return 0 if passed == total else 1
    finally:
        if args.keep_artifacts:
            print(f"Kept temporary files at {temporary_root}", flush=True)
        else:
            shutil.rmtree(temporary_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
