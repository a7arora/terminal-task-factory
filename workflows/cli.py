from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from dotenv import load_dotenv

from stages.distribution import load_distribution
from stages.stage_f import StageFSpecValidationError
from stages.stage_g import StageGReviewValidationError
from output.progress import ProgressReporter
from output.run_tracker import RunTracker, new_run_id
from workflows import PipelineContext, SequenceError, run_sequence
from workflows.preflight import WorkflowPreflightError, run_full_workflow_preflight
from workflows.stage_registry import get_stage_registry
from workflows.batch_policy import BatchExecutionError
from infra.calibration import configured_calibration_version


def _load_continuation_inputs(parser, output: Path, first: str, values: dict[str, object], artifacts: dict[str, Path]) -> None:
    """Load and validate the standard stage-folder handoff for a resumed run."""
    previous = chr(ord(first) - 1)
    if not output.is_dir():
        parser.error(f"partial run prerequisites are missing: output folder does not exist: {output}")

    def read(letter: str, filename: str) -> tuple[object, Path]:
        path = output / f"Stage {letter}" / filename
        try:
            return json.loads(path.read_text(encoding="utf-8")), path
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"finished Stage {letter} prerequisite is missing or invalid: {path} ({exc})") from exc

    # Require an explicit successful record from the immediately preceding stage.
    try:
        run = json.loads((output / "run.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        parser.error(f"partial run prerequisites are missing: {output / 'run.json'} ({exc})")
    if previous not in run.get("completed_stages", []):
        parser.error(f"partial run prerequisites are missing: Stage {previous} is not recorded as finished in {output / 'run.json'}")

    recorded_artifacts = run.get("artifacts", {})
    if isinstance(recorded_artifacts, dict):
        for name, raw_path in recorded_artifacts.items():
            if isinstance(name, str) and isinstance(raw_path, str):
                artifacts[name] = Path(raw_path)

    try:
        for letter in "CDEFGHIJ":
            if letter >= first:
                break
            if letter == "C":
                idea, path = read("C", "idea-after-editor.json")
                values.update(idea=idea, edited_idea=idea)
                artifacts["idea"] = path
            elif letter == "D":
                idea, path = read("D", "accepted-idea.json")
                values.update(idea=idea, edited_idea=idea, accepted_idea=idea)
                artifacts["accepted_idea"] = path
            elif letter == "E":
                report, path = read("E", "preflight.json")
                values["preflight"] = report
                artifacts["preflight"] = path
            elif letter == "F":
                spec, path = read("F", "task-spec.json")
                from stages.stage_f import _validate_spec
                idea = values.get("accepted_idea")
                if not isinstance(spec, dict) or not isinstance(idea, dict):
                    raise ValueError("Stage F requires a JSON task spec and the accepted Stage D idea")
                _validate_spec(spec, idea)
                values.update(spec_draft=spec, spec_path=path)
                artifacts["spec_draft"] = path
            elif letter == "G":
                spec, path = read("G", "revised-task-spec.json")
                status, status_path = read("G", "status.json")
                if not isinstance(status, dict) or status.get("status") != "spec_approved_by_reviser_loop":
                    raise ValueError("Stage G status.json does not record an approved finished spec")
                values.update(final_spec=spec, spec_path=path, approval_status=status_path)
                artifacts.update(final_spec=path, approval_status=status_path)
            elif letter == "H":
                values["stage_h_output"] = output / "Stage H"
                artifacts.setdefault("stage_h_output", output / "Stage H" / "task-package" / "manifest.json")
            elif letter == "I":
                values["stage_i_output"] = output / "Stage I"
                artifacts.setdefault("stage_i_output", output / "Stage I" / "report.json")
    except (ValueError, TypeError) as exc:
        parser.error(f"partial run prerequisites are not satisfied: {exc}")
    values["_resume_output"] = True


def main() -> None:
    # Load local credentials/config without overriding values already exported by the shell.
    project_root = Path(__file__).resolve().parents[1]
    project_env = project_root / ".env"
    load_dotenv(project_env, override=False)
    parser = argparse.ArgumentParser(description="Generate terminal-agent task packages")
    parser.add_argument("--output", type=Path, default=Path("generated_tasks"),
                        help="parent directory for task folders (default: generated_tasks)")
    parser.add_argument("--tracker-workbook", type=Path, help="single Excel workbook for TaskForge stage time and cost tracking")
    parser.add_argument("--count", type=int, default=1)
    run_mode = parser.add_mutually_exclusive_group(required=True)
    run_mode.add_argument("--stages", help="run an ordered sequence of stage letters, e.g. ABCDEFGI")
    run_mode.add_argument("--complete", action="store_true", help="run every registered stage in chronological order")
    parser.add_argument("--lineage-memory", type=Path, help="optional shared JSON lineage-memory file for Stage I")
    parser.add_argument("--experience-memory", type=Path, help="shared experience-card JSONL file (default: memory/experience_cards.jsonl)")
    parser.add_argument("--hide-artifacts", action="store_true", help="show stage progress without printing idea/spec artifact contents")
    parser.add_argument("--max-topic-draws", type=int, default=2, help="maximum topic draws per requested idea (hard cap: 2)")
    parser.add_argument("--calibration-version", choices=("v1", "baseline"),
                        default=configured_calibration_version(),
                        help="prompt calibration set to inject, or baseline to disable calibration")
    default_mcp_config = project_root / "config" / "github-referencetask-mcp-servers.json"
    parser.add_argument(
        "--mcp-config", type=Path, default=default_mcp_config,
        help=f"MCP server JSON config (default: {default_mcp_config}); used by stages that need MCP",
    )
    parser.add_argument("--baseline-config", type=Path, help="deprecated compatibility option; Stage E ignores it")
    args = parser.parse_args()
    if args.experience_memory is not None:
        os.environ["TASKFORGE_EXPERIENCE_MEMORY"] = str(args.experience_memory.expanduser().resolve())
    if args.output.exists() and not args.output.is_dir():
        parser.error(f"output path is not a directory: {args.output}")
    distribution_path = Path(__file__).resolve().parents[1] / "config" / "terminal-bench-4.0.0-topic-distribution.json"
    distribution = load_distribution(distribution_path)

    registry = get_stage_registry()
    sequence = "".join(registry) if args.complete else args.stages.upper()
    if args.complete or sequence == "".join(registry):
        try:
            report = run_full_workflow_preflight(args.mcp_config, args.output)
        except WorkflowPreflightError as exc:
            print(str(exc), file=sys.stderr)
            if exc.report.get("report_path"):
                print(f"Preflight report: {exc.report['report_path']}", file=sys.stderr)
            raise SystemExit(1)
        print(f"Full-workflow preflight passed: {report.get('report_path')}", flush=True)
    tracker = RunTracker(new_run_id(), args.tracker_workbook)

    initial: dict[str, object] = {}
    artifacts: dict[str, Path] = {}
    first = sequence[0]
    if first not in "AB":
        _load_continuation_inputs(parser, args.output, first, initial, artifacts)
        previous = chr(ord(first) - 1)
        artifact_for_stage = {
            "A": "topic", "B": "idea", "C": "edited_idea", "D": "novelty_review",
            "E": "preflight", "F": "spec_draft", "G": "final_spec",
            "H": "stage_h_output", "I": "stage_i_output",
        }.get(previous)
        handoff_artifact = artifacts.get(artifact_for_stage) if artifact_for_stage else None
        if handoff_artifact is not None:
            tracker.bind_artifact(handoff_artifact, task_key=str(args.output.resolve()))
        existing_task_dirs = {args.output.resolve()}
    else:
        existing_task_dirs = {
            path.resolve() for path in args.output.iterdir() if path.is_dir()
        } if args.output.exists() else set()

    reporter = ProgressReporter(args.output, total=args.count, show_artifacts=not args.hide_artifacts)
    context = PipelineContext(
        output_dir=args.output,
        options=args,
        distribution=distribution,
        progress=tracker.progress_callback(reporter),
        values=initial,
        artifacts=artifacts,
        output_dir_changed=reporter.set_output_dir,
    )
    try:
        asyncio.run(run_sequence(sequence, context, registry=registry))
    except BatchExecutionError as exc:
        print(str(exc), file=sys.stderr)
        for failure in exc.failures:
            print(
                f"Candidate {failure['candidate']} failed at Stage {failure['failed_stage']}: "
                f"{failure['error_type']}: {failure['error']} ({failure['output_dir']})",
                file=sys.stderr,
            )
        print(f"Campaign summary: {args.output / 'campaign.json'}", file=sys.stderr)
        raise SystemExit(1)
    except SequenceError as exc:
        parser.error(str(exc))
    except (StageFSpecValidationError, StageGReviewValidationError) as exc:
        parser.error(str(exc))
    print(f"Completed stage sequence {sequence}: {args.output.resolve()}")
    if first not in "AB":
        created_task_dirs = [args.output]
    else:
        created_task_dirs = sorted(
            (path for path in args.output.iterdir() if path.is_dir() and path.resolve() not in existing_task_dirs),
            key=lambda path: path.name,
        )
    for task_dir in created_task_dirs:
        print(f"Task folder: {task_dir.resolve()}")
        print(f"Run record: {task_dir / 'run.json'}")


if __name__ == "__main__":
    main()
