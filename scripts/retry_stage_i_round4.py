#!/usr/bin/env python3
"""Rerun only Stage I round 4 from a saved failed run's exact package snapshot."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Cannot read valid JSON from {path}: {exc}") from exc


def contains_credit_error(value: Any) -> bool:
    if isinstance(value, dict):
        if value.get("status") == 429 and str(value.get("code")) == "1113":
            return True
        return any(contains_credit_error(child) for child in value.values())
    if isinstance(value, list):
        return any(contains_credit_error(child) for child in value)
    return False


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repo_root))
    # The normal CLI loads the project .env before it starts Stage I. This
    # standalone recovery entry point calls the stage directly, so do that here.
    load_dotenv(repo_root / ".env", override=False)

    parser = argparse.ArgumentParser(
        description="Rerun Stage I round 4 from the snapshot used by the failed round."
    )
    parser.add_argument(
        "run_root",
        nargs="?",
        type=Path,
        default=repo_root / "generated_tasks" / "ML_Training",
        help="task run directory containing 'Stage I' (default: generated_tasks/ML_Training)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="new Stage I output directory (default: a timestamped sibling of the failed run)",
    )
    args = parser.parse_args()

    run_root = args.run_root.expanduser().resolve()
    stage_i = run_root / "Stage I"
    failed_report = stage_i / "report.json"
    failed_status = stage_i / "status.json"
    round_four = stage_i / "round-4"
    source_snapshot = round_four / "working-stage-h"

    if read_json(failed_status).get("status") != "failed":
        raise SystemExit(f"Expected a failed Stage I run at {stage_i}")
    if not failed_report.is_file():
        raise SystemExit(f"Missing Stage I report: {failed_report}")
    if not (source_snapshot / "status.json").is_file() or not (
        source_snapshot / "task-package" / "manifest.json"
    ).is_file():
        raise SystemExit(f"Round 4 package snapshot is incomplete: {source_snapshot}")

    # Require evidence that each of the original three trials stopped on the
    # known credit-exhaustion response before spending API credits again.
    for trial_index in range(1, 4):
        result_path = round_four / f"trial-{trial_index}" / "trial-result.json"
        result = read_json(result_path)
        if result.get("status") != "failed" or not contains_credit_error(result):
            raise SystemExit(
                f"Trial {trial_index} is not recorded as a failed 429/code 1113 run: {result_path}"
            )

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output_dir = (
        args.output.expanduser().resolve()
        if args.output
        else stage_i / f"round-4-retry-{timestamp}"
    )
    if output_dir.exists():
        raise SystemExit(f"Refusing to overwrite existing output: {output_dir}")

    from stages.stage_i.refinement_loop import run_refinement_loop

    lineage_memory = stage_i / "lineage-memory.json"

    def progress(event: dict[str, Any]) -> None:
        stage = event.get("stage", "Stage I")
        state = event.get("state", "")
        message = event.get("message", "")
        print(f"[{stage}] {state}: {message}", flush=True)

    print(f"Round 4 input snapshot: {source_snapshot}", flush=True)
    print(f"Retry output: {output_dir}", flush=True)
    report_path = run_refinement_loop(
        source_snapshot,
        output_dir,
        lineage_memory if lineage_memory.is_file() else None,
        progress=progress,
        max_rounds=1,
        round_offset=3,
        initial_wait_seconds=0,
        preverified_report_path=stage_i / "round-4" / "verification" / "report.json",
    )
    print(f"Round 4 retry report: {report_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
