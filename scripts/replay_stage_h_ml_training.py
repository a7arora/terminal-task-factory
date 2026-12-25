"""Run Stage H on the saved ML Training Stage G replay with upstream history enabled."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

DEFAULT_REPLAY = ROOT / "output" / "stage-g-replay-20261222T195431346448Z"
REPOSITORY = "victoresque/pytorch-template"


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


async def run(replay: Path, output: Path) -> int:
    from infra import stage_h_environment
    from infra.repository_source import stage_e_repository_source
    from stages.stage_h import _generation_claude, task_package_generation

    replay = replay.resolve()
    source = replay / "ML_Training"
    summary = read_json(replay / "summary.json")["ML_Training"]
    if summary["status"] != "approved":
        raise ValueError("The saved ML Training replay was not approved")
    spec = read_json(source / "revised-task-spec.json")
    preflight = read_json(ROOT / "generated_tasks/ML_Training/Stage E/preflight.json")
    repository = stage_e_repository_source(preflight)
    if not repository or repository["owner_and_name"] != REPOSITORY:
        raise ValueError("Unexpected ML Training repository")
    if spec.get("history_plan") is not None:
        raise ValueError("This experiment expects an upstream repository without a synthetic history_plan")

    rounds = []
    for kind, label in (("spec", "spec_review_rounds"), ("information", "information_review_rounds")):
        entries = []
        for number in range(1, 4):
            path = source / f"{kind}-{number}" / "review.json"
            if path.exists():
                entries.append({"reviewer": number, **read_json(path)})
        rounds.append((label, entries))

    output.mkdir(parents=True, exist_ok=False)
    spec_path = output / "revised-task-spec.json"
    write_json(spec_path, spec)
    write_json(output / "stage-g-review.json", {
        "status": "completed", "generations": [{"generation": 1, **dict(rounds)}],
    })
    approval = output / "stage-g-status.json"
    write_json(approval, {
        "status": "spec_approved_by_reviser_loop", "task_spec": str(spec_path),
        "stage_g_review": str(output / "stage-g-review.json"),
    })
    original_profile = stage_h_environment.authoring_profile

    def history_profile(repo):
        profile = original_profile(repo)
        if repo and repo.get("owner_and_name") == REPOSITORY:
            profile.update(build_image=True, include_git_history=True)
            profile["required_executables"] = list(dict.fromkeys(
                [*profile.get("required_executables", []), "git"]
            ))
        return profile

    def progress(event):
        print(f"[Stage H] {event}", flush=True)

    print(f"Output: {output}", flush=True)
    print("Enabling upstream Git history for this run only. The spec also requests authored "
          "refactor commits; upstream history alone cannot supply those.", flush=True)
    try:
        with (
            patch.object(stage_h_environment, "authoring_profile", history_profile),
            patch.object(_generation_claude, "authoring_profile", history_profile),
            patch.object(task_package_generation, "authoring_profile", history_profile),
        ):
            await task_package_generation.run_task_package_generation(
                spec_path, approval, output / "Stage H", stage_e_report=preflight,
                progress=progress, calibration_version="v1",
            )
    finally:
        h = output / "Stage H"
        repo = h / "task-package/workspace/repository"
        git_dir = repo / ".git"
        report = {
            "git_metadata_directory_present": git_dir.is_dir(),
            "git_head_present": (git_dir / "HEAD").is_file(),
            "git_objects_present": (git_dir / "objects").is_dir(),
            "stage_h_status": read_json(h / "status.json").get("status") if (h / "status.json").is_file() else None,
            "authoring_environment": read_json(h / "authoring-environment.json")
            if (h / "authoring-environment.json").is_file() else None,
            "synthetic_refactor_commits_verified": False,
        }
        write_json(output / "history-check.json", report)
        print(json.dumps(report, indent=2), flush=True)
    return int(report["stage_h_status"] != "implementation_useable")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", type=Path, default=DEFAULT_REPLAY)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    load_dotenv(ROOT / ".env", override=False)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    output = (args.output or ROOT / "output" / f"stage-h-ml-training-{stamp}").resolve()
    return asyncio.run(run(args.replay, output))


if __name__ == "__main__":
    raise SystemExit(main())
