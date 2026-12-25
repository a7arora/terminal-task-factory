"""Copy Hardware Task Smoke, review its Stage H package, then smoke-test Stage I."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SOURCE = ROOT / "generated_tasks/Hardware_Task_Smoke"
DEFAULT = ROOT / "generated_tasks/Hardware_Task_Smoke_2"


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def prepare(source: Path, dest: Path):
    if dest.exists():
        raise FileExistsError(f"Refusing to overwrite {dest}")
    if not (source / "Stage H/task-package/manifest.json").is_file():
        raise FileNotFoundError("Source has no Stage H package")
    dest.mkdir(parents=True)
    # Copy the reviewed specification and package, omitting old execution logs
    # and all Stage I results. Fresh verification is required below.
    shutil.copytree(source / "Stage G", dest / "Stage G", symlinks=True)
    h = dest / "Stage H"
    h.mkdir()
    shutil.copytree(source / "Stage H/task-package", h / "task-package", symlinks=True)
    status = json.loads((source / "Stage H/status.json").read_text())
    status.update(status="implementation_generated_unverified",
                  stage_g_spec=str(dest / "Stage G/revised-task-spec.json"),
                  task_package=str(h / "task-package"))
    status.pop("verification_report", None)
    write_json(h / "status.json", status)
    g_status = dest / "Stage G/status.json"
    approval = json.loads(g_status.read_text())
    approval.update(task_spec=str(dest / "Stage G/revised-task-spec.json"),
                    stage_g_review=str(dest / "Stage G/review.json"))
    write_json(g_status, approval)
    manifest = h / "task-package/manifest.json"
    data = json.loads(manifest.read_text())
    data["source_spec"] = str(dest / "Stage G/revised-task-spec.json")
    data["implementation_status"] = "generated_unverified"
    write_json(manifest, data)
    write_json(dest / "run.json", {
        "sequence": "I", "status": "prepared",
        "calibration_version": json.loads((source / "run.json").read_text()).get("calibration_version", "v1"),
        "artifacts": {"stage_h_output": str(manifest)},
    })


async def review_and_verify(dest: Path):
    from dotenv import load_dotenv
    from stages.stage_h.h_reviewer import run_h_reviewer
    from stages.stage_h.task_package_generation import _make_runtime_verifier, _verify_and_repair

    load_dotenv(ROOT / ".env", override=False)
    h = dest / "Stage H"
    spec = dest / "Stage G/revised-task-spec.json"
    approval = dest / "Stage G/status.json"
    manifest = json.loads((h / "task-package/manifest.json").read_text())
    source = manifest.get("source_repository")
    await run_h_reviewer(h, spec, approval, None, source)
    verifier = _make_runtime_verifier(h, spec, approval, source)
    await _verify_and_repair(h, spec, approval, verifier)
    status = json.loads((h / "status.json").read_text())
    if status.get("status") != "implementation_useable":
        raise RuntimeError("Post-review verification and repair did not produce a usable package")
    print(f"H-Reviewer and verification completed. Report: {status.get('verification_report')}", flush=True)


async def stage_i(dest: Path):
    from dotenv import load_dotenv
    from output.progress import ProgressReporter
    from output.run_tracker import RunTracker, new_run_id
    from stages.distribution import load_distribution
    from workflows import PipelineContext, run_sequence

    load_dotenv(ROOT / ".env", override=False)
    h = dest / "Stage H"
    if json.loads((h / "status.json").read_text()).get("status") != "implementation_useable":
        raise ValueError("Stage H must pass fresh verification")
    if (dest / "Stage I").exists():
        raise FileExistsError("Stage I output already exists")
    manifest = h / "task-package/manifest.json"
    record = json.loads((dest / "run.json").read_text())
    reporter = ProgressReporter(dest, total=1, show_artifacts=False)
    tracker = RunTracker(new_run_id())
    tracker.bind_artifact(manifest, task_key=str(dest))
    options = SimpleNamespace(count=1, calibration_version=record.get("calibration_version", "v1"),
                              baseline_config=None, lineage_memory=None, experience_memory=None)
    context = PipelineContext(
        output_dir=dest, options=options,
        distribution=load_distribution(ROOT / "config/terminal-bench-4.0.0-topic-distribution.json"),
        progress=tracker.progress_callback(reporter),
        values={"_resume_output": True, "stage_h_output": h},
        artifacts={"stage_h_output": manifest}, output_dir_changed=reporter.set_output_dir,
    )
    await run_sequence("I", context)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=SOURCE)
    parser.add_argument("--folder", type=Path, default=DEFAULT)
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--resume-review", action="store_true", help="Review an already prepared copy")
    parser.add_argument("--stage-i-worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    dest = args.folder.resolve()
    if args.stage_i_worker:
        asyncio.run(stage_i(dest))
        return
    if not args.resume_review:
        prepare(args.source.resolve(), dest)
    if args.prepare_only:
        print(f"Prepared {dest}")
        return
    if (dest / "Stage I").exists() or (dest / "Stage H/h-reviewer").exists():
        raise FileExistsError("Review or Stage I output already exists; use a fresh copy")
    asyncio.run(review_and_verify(dest))
    # A separate process allows the wall-clock limit to include synchronous
    # Stage I work. Terminate its process group on timeout.
    proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()),
                             "--folder", str(dest), "--stage-i-worker"], start_new_session=True)
    try:
        code = proc.wait(timeout=300)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        print("Stage I reached its five-minute limit. Partial artifacts remain.", file=sys.stderr)
        return
    if code:
        raise SystemExit(code)


if __name__ == "__main__":
    main()
