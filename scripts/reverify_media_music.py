"""Rerun Stage H verification for the saved Media Music package after a harness fix."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", type=Path, default=ROOT / "generated_tasks/Media_Music")
    args = parser.parse_args()
    folder = args.folder.resolve()
    stage_h = folder / "Stage H"
    status_path = stage_h / "status.json"
    manifest_path = stage_h / "task-package/manifest.json"
    for path in (status_path, manifest_path, folder / "Stage G/revised-task-spec.json"):
        if not path.is_file():
            parser.error(f"Missing required file: {path}")

    from dotenv import load_dotenv
    from stages.stage_h.package_verification import run_package_verification
    from stages.stage_h.task_package_generation import _mark_package_status

    load_dotenv(ROOT / ".env", override=False)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    report_dir = stage_h / "verification" / f"submission-harness-recheck-{stamp}"
    _mark_package_status(stage_h, "implementation_generated_unverified")
    print(f"Verifying {stage_h}", flush=True)
    try:
        report_path = run_package_verification(stage_h, report_dir)
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except Exception:
        _mark_package_status(stage_h, "implementation_unuseable")
        raise
    passed = report.get("automated_status") == "passed"
    _mark_package_status(
        stage_h, "implementation_useable" if passed else "implementation_unuseable", report_path
    )
    print(f"Automated status: {report.get('automated_status')}")
    print(f"Report: {report_path}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
