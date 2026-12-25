#!/usr/bin/env python3
"""Finish grading and judge a saved Round 4 retry without rerunning solvers."""

from __future__ import annotations

import argparse
import json
import shutil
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


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repo_root))
    load_dotenv(repo_root / ".env", override=False)

    parser = argparse.ArgumentParser(
        description="Regrade saved Round 4 work and run its judge; does not rerun solvers."
    )
    parser.add_argument("retry_output", type=Path, help="existing timestamped round-4-retry directory")
    args = parser.parse_args()
    output = args.retry_output.expanduser().resolve()
    round_dir = output / "round-4"
    stage_h = round_dir / "working-stage-h"
    package = stage_h / "task-package"
    source_stage_i = output.parent
    verification = source_stage_i / "round-4" / "verification" / "report.json"
    report_path = output / "report.json"

    if not report_path.is_file() or not package.is_dir():
        raise SystemExit(f"Not a complete saved Round 4 retry: {output}")
    if read_json(report_path).get("status") != "failed":
        raise SystemExit("Refusing to resume: the retry report is not marked failed.")
    verification_report = read_json(verification)
    if verification_report.get("automated_status") != "passed":
        raise SystemExit(f"Round 4 verification did not pass: {verification}")
    image = verification_report.get("image_build", {}).get("runtime_image", {}).get("tag")
    archive = verification_report.get("image_export", {}).get("archive")
    sandbox_policy = verification_report.get("sandbox_policy", {})
    if not image or not archive or not Path(archive).is_file():
        raise SystemExit("Verified runtime image tag or archive is missing.")

    from infra.backends.sandbox import DockerSandbox
    from infra.pipeline_limits import agent_limits
    from stages.stage_h.package_verification import grade_stage_i_workspace_snapshot
    from stages.stage_i._judge_agent import RefinementJudgeAgent
    from stages.stage_i._timeline import build_trial_timeline
    from stages.stage_i.refinement_loop import (
        SOLVER_TRIALS_PER_ROUND,
        _accept_verifiable_round_without_revision,
        _copy_verification_evidence_for_judge,
        _judge_response_warnings,
        _package_evidence,
        _prompt,
        _replace,
        _score_with_package_grader,
        _validate_score,
    )

    trial_records: list[dict[str, Any]] = []
    for index in range(1, SOLVER_TRIALS_PER_ROUND + 1):
        trial_dir = round_dir / f"trial-{index}"
        result_path = trial_dir / "trial-result.json"
        if index == 1 and not result_path.is_file():
            # Solver 1's agent result and workspace survived; only its first
            # workspace-copy grading attempt was interrupted by a full disk.
            solver = read_json(trial_dir / "solver_trajectories" / "result.json")
            if solver.get("finish"):
                raise SystemExit("Solver 1 has a finish submission; expected its saved workspace snapshot.")
            grader_dir = trial_dir / "workspace-snapshot-grader-recovered"
            if grader_dir.exists():
                prior_result = grader_dir / "result.json"
                prior_error = read_json(prior_result) if prior_result.is_file() else {}
                detail = str(prior_error.get("build", {}).get("stderr", ""))
                if prior_error.get("status") != "error" or "docker API" not in detail:
                    raise SystemExit(f"Refusing to overwrite recovered grader output: {grader_dir}")
                shutil.rmtree(grader_dir)
            grader_result = grade_stage_i_workspace_snapshot(
                stage_h, trial_dir / "workspace", grader_dir, docker_image=image
            )
            scoring = _score_with_package_grader(
                grader_result, _package_evidence(package)["rubric"]
            )
            rubric_scores = _validate_score(scoring, _package_evidence(package)["rubric"])
            rubric_pass = bool(scoring["grader_passed"] and all(item["satisfied"] for item in rubric_scores))
            write_json(trial_dir / "scoring.json", scoring)
            timeline = build_trial_timeline(
                Path(solver["transcript"]), trial_dir / "timeline.md", trial_index=index
            )
            trial = {
                "trial_index": index,
                "workspace": str((trial_dir / "workspace").resolve()),
                "status": solver.get("status", "failed"),
                "solver": solver,
                "solver_result": str(trial_dir / "solver_trajectories" / "result.json"),
                "transcript": solver.get("transcript"),
                "timeline": str(timeline),
                "estimated_glm_cost_usd": solver.get("estimated_glm_cost_usd"),
                "grader": str(grader_dir / "result.json"),
                "scoring": str(trial_dir / "scoring.json"),
                "grader_passed": scoring["grader_passed"],
                "rubric_pass": rubric_pass,
                "submission_mode": "workspace_snapshot",
                "graded_after_timeout": bool(solver.get("timed_out")),
                "deliverable_files": [],
            }
            write_json(trial_dir / "workspace-snapshot.json", {
                "file_count": len(grader_result.get("submitted_files", [])),
                "files": grader_result.get("submitted_files", []),
                "workspace_sha256_before_grading": grader_result.get("workspace_sha256_before_grading"),
                "grader": str(grader_dir / "result.json"),
            })
            write_json(result_path, trial)
            print(f"Solver 1 snapshot regraded: rubric_pass={rubric_pass}", flush=True)
        elif not result_path.is_file():
            raise SystemExit(f"Missing saved trial result: {result_path}")
        trial_records.append(read_json(result_path))

    solved_count = sum(bool(trial.get("rubric_pass")) for trial in trial_records)
    summaries = []
    for trial in trial_records:
        summary = {
            key: trial.get(key) for key in (
                "trial_index", "status", "grader_passed", "rubric_pass", "submission_mode",
                "graded_after_timeout", "estimated_glm_cost_usd", "estimated_cumulative_solver_cost_usd",
            )
        }
        trial_root = f"/workspace/trials/trial-{trial['trial_index']}"
        summary.update({
            "grader": f"{trial_root}/grader/result.json" if trial.get("grader") else None,
            "scoring": f"{trial_root}/scoring.json" if trial.get("scoring") else None,
            "solver_result": f"{trial_root}/solver/result.json" if trial.get("solver_result") else None,
            "transcript": f"{trial_root}/solver/tool-transcript.json" if trial.get("transcript") else None,
            "timeline": f"{trial_root}/timeline.md" if trial.get("timeline") else None,
        })
        summaries.append(summary)
    write_json(round_dir / "trials.json", summaries)

    judge_workspace = round_dir / "judge-workspace-resumed"
    judge_output = round_dir / "judge_trajectories_resumed"
    if judge_workspace.exists() or judge_output.exists():
        raise SystemExit("A resumed judge workspace/output already exists; refusing to overwrite it.")
    judge_workspace.mkdir()
    shutil.copytree(package, judge_workspace / "package", symlinks=True)
    trials_target = judge_workspace / "trials"
    trials_target.mkdir()
    for index in range(1, SOLVER_TRIALS_PER_ROUND + 1):
        copied_trial = trials_target / f"trial-{index}"
        shutil.copytree(round_dir / f"trial-{index}", copied_trial, symlinks=True)
        # The judge prompt uses the stable /solver/ path, while older runs
        # persisted this directory as solver_trajectories/.
        solver_trajectories = copied_trial / "solver_trajectories"
        if solver_trajectories.is_dir() and not (copied_trial / "solver").exists():
            shutil.copytree(solver_trajectories, copied_trial / "solver")
    _copy_verification_evidence_for_judge(verification, verification_report, judge_workspace)

    evidence = _package_evidence(package)
    judge_prompt = _replace(_prompt("stage_i_judge.md"), {
        "TASK_PROMPT": evidence["task_prompt"],
        "RUBRIC": json.dumps(evidence["rubric"], ensure_ascii=False),
        "TRIAL_SUMMARIES": json.dumps(summaries, ensure_ascii=False),
        "SOLVED_TRIAL_COUNT": str(solved_count),
        "TRIAL_COUNT": str(SOLVER_TRIALS_PER_ROUND),
        "STAGE_J_VERIFICATION": json.dumps(verification_report, ensure_ascii=False),
        "ROUND_INDEX": "4",
    })
    sandbox = DockerSandbox(
        image, Path(archive), judge_workspace, round_dir / "judge-sandbox-resumed", sandbox_policy
    )
    judge = RefinementJudgeAgent(
        judge_output, sandbox, max_cost_usd=float(agent_limits("I", "judge")["cost_limit_usd"]),
        progress=lambda event: print(
            f"[I/round-4/judge] {event.get('state', '')}: {event.get('message', '')}", flush=True
        ),
    ).run(judge_prompt)
    if judge.get("agent_status") != "completed":
        write_json(round_dir / "judge-resume-error.json", judge)
        raise SystemExit(judge.get("error") or "Judge did not complete; solver work remains saved.")

    write_json(round_dir / "judge-report.json", judge)
    warnings = _judge_response_warnings(judge)
    verifiable = judge.get("verifiable") is True and not warnings
    difficulty = ("hard" if solved_count == 0 else "easy" if solved_count == 3 else "moderate") if verifiable else None
    round_record = {
        "round": 4,
        "revision_count_before_round": 0,
        "verification": str(verification),
        "trials": summaries,
        "verification_package_snapshot": str(stage_h.resolve()),
        "judge": str(round_dir / "judge-report.json"),
        "judge_result": str(judge_output / "result.json"),
        "judge_transcript": judge.get("transcript"),
        "verifiable": verifiable,
        "grading_issues": judge.get("grading_issues") is True,
        "task_issues": judge.get("task_issues") is True,
        "difficulty": difficulty,
        "observed_difficulty": "hard" if solved_count == 0 else "easy" if solved_count == 3 else "moderate",
        "solved_trial_count": solved_count,
        "trial_count": SOLVER_TRIALS_PER_ROUND,
        "judge_response_warnings": warnings,
    }
    final_disposition = (
        ("accepted_hard" if difficulty == "hard" else "accepted_moderate")
        if _accept_verifiable_round_without_revision(
            verifiable=verifiable, solved_count=solved_count, judge_response_warnings=warnings
        )
        else "retained_best_verifiable" if verifiable else "discarded_unverifiable"
    )
    retained = verifiable
    if retained:
        candidate = round_dir / "verifiable-candidate"
        if not candidate.exists():
            shutil.copytree(package, candidate, symlinks=True)
    report = read_json(report_path)
    report.pop("error", None)
    report["rounds"] = [round_record]
    report["selected_round"] = 4 if retained else None
    report["difficulty"] = difficulty if retained else None
    report["solved_trial_count"] = solved_count if retained else None
    report["selected_task_package"] = str((stage_h / "task-package").resolve()) if retained else None
    report["status"] = final_disposition
    report["accepted"] = retained
    report["benchmark_retained"] = retained
    report["glm_solved"] = retained and solved_count > 0
    report["glm_submitted"] = any(trial.get("submission_mode") == "finish" for trial in trial_records)
    report["workspace_snapshot_graded_trial_count"] = sum(
        trial.get("submission_mode") == "workspace_snapshot" for trial in trial_records
    )
    report["workspace_snapshot_passed_trial_count"] = sum(
        trial.get("submission_mode") == "workspace_snapshot" and trial.get("rubric_pass")
        for trial in trial_records
    )
    report["estimated_glm_solver_cost_usd"] = sum(
        float(trial.get("estimated_glm_cost_usd") or 0) for trial in trial_records
    )
    report["estimated_glm_judge_cost_usd"] = float(judge.get("estimated_glm_cost_usd") or 0)
    report["estimated_glm_reviser_cost_usd"] = 0.0
    report["estimated_glm_total_cost_usd"] = (
        report["estimated_glm_solver_cost_usd"] + report["estimated_glm_judge_cost_usd"]
    )
    report["completed_at_utc"] = datetime.now(timezone.utc).isoformat()
    write_json(report_path, report)
    write_json(output / "status.json", {
        "status": final_disposition,
        "difficulty": report["difficulty"],
        "glm_solved": report["glm_solved"],
        "benchmark_retained": retained,
        "report": str(report_path),
    })
    print(f"Round 4 judge complete: verifiable={verifiable}; rubric passes={solved_count}/3; status={final_disposition}")
    print(f"Judge report: {round_dir / 'judge-report.json'}")
    print(f"Stage I report: {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
