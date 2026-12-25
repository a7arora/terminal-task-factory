"""Prepare a separate Hardware RTL handoff and run the normal Stage H handler."""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SOURCE = ROOT / "generated_tasks" / "Hardware_RTL"
DEFAULT_DEST = ROOT / "generated_tasks" / "Hardware_Task_Smoke"


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def prepare(destination: Path) -> None:
    from infra.dependency_plan import parse_environment_plan

    if destination.exists():
        raise FileExistsError(f"Refusing to overwrite {destination}")
    spec = read_json(SOURCE / "Stage G/revised-task-spec.json")
    env = spec["environment_plan"]
    expected = [
        "iverilog and vvp",
        "git (for history investigation)",
        "RISC-V GCC cross-toolchain",
    ]
    old = env.get("dependencies")
    if not isinstance(old, list) or len(old) != len(expected) or any(
        not isinstance(item, str) or not item.startswith(prefix)
        for item, prefix in zip(old, expected)
    ):
        raise ValueError("Stage G dependencies changed; review the smoke-test mapping before preparing")
    # The compiler produces the prebuilt firmware during authoring. The solver
    # needs the simulator, history tools and Makefile entry points.
    simulator = {"package": "iverilog", "version": "", "executables": ["iverilog", "vvp"]}
    git = {"package": "git", "version": "", "executables": ["git"]}
    make = {"package": "make", "version": "", "executables": ["make"]}
    host_cc = {"package": "gcc", "version": "", "executables": ["gcc"]}
    cross_cc = {
        "package": "gcc-riscv64-unknown-elf", "version": "",
        "executables": ["riscv64-unknown-elf-gcc"],
    }
    cross_binutils = {
        "package": "binutils-riscv64-unknown-elf", "version": "",
        "executables": ["riscv64-unknown-elf-objcopy"],
    }
    env.pop("dependencies")
    env["authoring"] = {"dependencies": {
        "python": [], "os": [simulator, git, make, host_cc, cross_cc, cross_binutils],
    }}
    env["solver"] = {"dependencies": {"python": [], "os": [simulator, git, make]}}
    env["starting_state"] = env["starting_state"].replace(
        "Ubuntu 22.04-based container", "Debian-based Python 3.12 container"
    ).replace("provisional 11.x from Ubuntu apt", "Debian apt package version resolved during image build")
    parse_environment_plan(env)

    # Copy the historical artifacts as recorded. Only the copied final
    # specification and its handoff paths are changed.
    destination.mkdir(parents=True)
    for letter in "ABCDEFG":
        shutil.copytree(SOURCE / f"Stage {letter}", destination / f"Stage {letter}")
    spec_path = destination / "Stage G/revised-task-spec.json"
    write_json(spec_path, spec)
    status_path = destination / "Stage G/status.json"
    status = read_json(status_path)
    status["task_spec"] = str(spec_path)
    status["stage_g_review"] = str(destination / "Stage G/review.json")
    write_json(status_path, status)
    run = read_json(SOURCE / "run.json")
    run["completed_stages"] = list("ABCDEFG")
    run["sequence"] = "ABCDEFGH"
    run["status"] = "prepared"
    run.pop("failed_stage", None)
    run.pop("error_type", None)
    run.pop("error", None)
    run["artifacts"] = {
        key: str(destination / Path(value).relative_to(SOURCE.relative_to(ROOT)))
        for key, value in run.get("artifacts", {}).items()
        if key != "stage_h_output" and Path(value).is_relative_to(SOURCE.relative_to(ROOT))
    }
    write_json(destination / "run.json", run)
    write_json(destination / "smoke-preparation.json", {
        "source": str(SOURCE), "changed_spec": str(spec_path),
        "note": "Stage F and review transcripts are historical. Only the copied final Stage G spec has the new dependency plan.",
        "assumptions": [
            "Debian package names are used for the simulator and RISC-V toolchain.",
            "Firmware build should use CROSS=riscv64-unknown-elf- when the upstream prefix differs.",
            "OS versions are resolved at image build time.",
        ],
    })


async def run(destination: Path) -> None:
    from dotenv import load_dotenv
    from output.progress import ProgressReporter
    from output.run_tracker import RunTracker, new_run_id
    from stages.distribution import load_distribution
    from stages.stage_h._generation_common import _validate_approval
    from infra.repository_source import stage_e_repository_source
    from workflows import PipelineContext, run_sequence

    load_dotenv(ROOT / ".env", override=False)
    if (destination / "Stage H").exists():
        raise FileExistsError("Stage H output already exists; use a fresh smoke destination")
    spec_path = destination / "Stage G/revised-task-spec.json"
    approval = destination / "Stage G/status.json"
    preflight_path = destination / "Stage E/preflight.json"
    preflight = read_json(preflight_path)
    spec, _ = _validate_approval(spec_path, approval, stage_e_repository_source(preflight))
    distribution = load_distribution(ROOT / "config/terminal-bench-4.0.0-topic-distribution.json")
    reporter = ProgressReporter(destination, total=1, show_artifacts=False)
    tracker = RunTracker(new_run_id())
    tracker.bind_artifact(spec_path, task_key=str(destination))
    options = SimpleNamespace(count=1, calibration_version=read_json(destination / "run.json").get("calibration_version", "v1"),
                              baseline_config=None)
    context = PipelineContext(
        output_dir=destination, options=options, distribution=distribution,
        progress=tracker.progress_callback(reporter),
        values={"_resume_output": True, "final_spec": spec, "spec_path": spec_path,
                "approval_status": approval, "preflight": preflight},
        artifacts={"final_spec": spec_path, "approval_status": approval, "preflight": preflight_path},
        output_dir_changed=reporter.set_output_dir,
    )
    await run_sequence("H", context)
    print(f"Stage H run record: {destination / 'run.json'}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, default=DEFAULT_DEST)
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args()
    destination = args.destination.resolve()
    if args.prepare_only:
        prepare(destination)
        print(f"Prepared {destination}")
    else:
        asyncio.run(run(destination))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
