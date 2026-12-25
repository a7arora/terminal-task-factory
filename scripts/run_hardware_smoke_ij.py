"""Resume the verified Hardware smoke package through the normal Stage I/J runner."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def run(folder: Path) -> None:
    from dotenv import load_dotenv
    from output.progress import ProgressReporter
    from output.run_tracker import RunTracker, new_run_id
    from stages.distribution import load_distribution
    from workflows import PipelineContext, run_sequence

    load_dotenv(ROOT / ".env", override=False)
    status = json.loads((folder / "Stage H/status.json").read_text(encoding="utf-8"))
    if status.get("status") not in {"implementation_useable", "implementation_verified"}:
        raise ValueError("Stage H must have a verified usable package")
    for letter in "IJ":
        if (folder / f"Stage {letter}").exists():
            raise FileExistsError(f"Stage {letter} output already exists; refusing to overwrite it")
    manifest = folder / "Stage H/task-package/manifest.json"
    if not manifest.is_file():
        raise FileNotFoundError(manifest)
    run_record = json.loads((folder / "run.json").read_text(encoding="utf-8"))
    distribution = load_distribution(ROOT / "config/terminal-bench-4.0.0-topic-distribution.json")
    reporter = ProgressReporter(folder, total=1, show_artifacts=False)
    tracker = RunTracker(new_run_id())
    tracker.bind_artifact(manifest, task_key=str(folder))
    options = SimpleNamespace(count=1, calibration_version=run_record.get("calibration_version", "v1"),
                              baseline_config=None, lineage_memory=None, experience_memory=None)
    context = PipelineContext(
        output_dir=folder, options=options, distribution=distribution,
        progress=tracker.progress_callback(reporter),
        values={"_resume_output": True, "stage_h_output": folder / "Stage H"},
        artifacts={"stage_h_output": manifest},
        output_dir_changed=reporter.set_output_dir,
    )
    await run_sequence("IJ", context)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", type=Path, default=ROOT / "generated_tasks/Hardware_Task_Smoke")
    args = parser.parse_args()
    asyncio.run(run(args.folder.resolve()))


if __name__ == "__main__":
    main()
