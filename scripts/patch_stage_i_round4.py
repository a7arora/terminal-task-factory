#!/usr/bin/env python3
"""Resume a failed Stage I Round 4 judge, finalize selection/report, then run Stage J.

This recovery path reuses saved solver trials and Stage I package verification. It
does not rerun any solver or change the pipeline's deterministic grading results.
"""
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


def candidate_rank(difficulty: str) -> int:
    return {"hard": 3, "moderate": 2, "easy": 1}[difficulty]


def select_best_version(stage_i: Path, rounds: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Mirror Stage I selection: verifiable only; hardest wins, latest breaks ties."""
    selected: dict[str, Any] | None = None
    for record in rounds:
        if record.get("verifiable") is not True or record.get("judge_response_warnings"):
            continue
        difficulty = record.get("difficulty")
        if difficulty not in {"hard", "moderate", "easy"}:
            continue
        round_dir = stage_i / f"round-{record['round']}"
        package = round_dir / "verifiable-candidate"
        if not package.is_dir():
            snapshot = record.get("verification_package_snapshot")
            if isinstance(snapshot, str):
                possible = Path(snapshot) / "task-package"
                if possible.is_dir():
                    package = possible
        if not package.is_dir():
            continue
        candidate = {
            "round": record["round"],
            "difficulty": difficulty,
            "solved_trial_count": record.get("solved_trial_count"),
            "package": package,
        }
        if selected is None or candidate_rank(difficulty) >= candidate_rank(selected["difficulty"]):
            selected = candidate
    return selected


def update_run_summaries(run_root: Path, report_path: Path, stage_j_report: Path) -> None:
    run_path = run_root / "run.json"
    if run_path.is_file():
        run = read_json(run_path)
        stages = list(run.get("completed_stages", []))
        for stage in ("I", "J"):
            if stage not in stages:
                stages.append(stage)
        run.update({
            "status": "completed",
            "completed_stages": stages,
            "artifacts": {
                **run.get("artifacts", {}),
                "stage_i_output": str(report_path),
                "stage_i_report": str(report_path),
                "stage_j_report": str(stage_j_report),
            },
        })
        for key in ("failed_stage", "error_type", "error"):
            run.pop(key, None)
        write_json(run_path, run)

    campaign_path = run_root.parent / "campaign.json"
    if campaign_path.is_file():
        campaign = read_json(campaign_path)
        failures = [
            item for item in campaign.get("failures", [])
            if Path(str(item.get("candidate_id", ""))).resolve() != run_root.resolve()
        ]
        campaign.update({
            "status": "completed" if not failures else "failed",
            "failed_candidates": len(failures),
            "failures": failures,
        })
        campaign.setdefault("completed_candidates", [])
        if not any(Path(str(item.get("candidate_id", ""))).resolve() == run_root.resolve()
                   for item in campaign["completed_candidates"]):
            campaign["completed_candidates"].append({
                "candidate": 1,
                "candidate_id": str(run_root.resolve()),
                "output_dir": str(run_root),
                "status": "completed",
            })
        write_json(campaign_path, campaign)


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repo_root))
    load_dotenv(repo_root / ".env", override=False)

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "run_root", nargs="?", type=Path,
        default=repo_root / "generated_tasks" / "Security_Cryptography_4",
        help="candidate directory containing Stage I (default: Security_Cryptography_4)",
    )
    parser.add_argument("--experience-memory", type=Path, help="optional Stage J experience-card store")
    parser.add_argument(
        "--attempt-name", default="retry2",
        help="suffix for isolated judge artifacts when a previous recovery attempt failed",
    )
    args = parser.parse_args()
    if not args.attempt_name.replace("-", "").replace("_", "").isalnum():
        raise SystemExit("--attempt-name may contain only letters, digits, hyphens, and underscores")

    run_root = args.run_root.expanduser().resolve()
    stage_i = run_root / "Stage I"
    report_path = stage_i / "report.json"
    status_path = stage_i / "status.json"
    round_dir = stage_i / "round-4"
    stage_h = round_dir / "working-stage-h"
    package = stage_h / "task-package"
    verification_path = round_dir / "verification" / "report.json"
    stage_j_dir = run_root / "Stage J"

    if not report_path.is_file() or not status_path.is_file() or not package.is_dir():
        raise SystemExit(f"Incomplete Stage I recovery inputs under {stage_i}")
    prior_status = read_json(status_path)
    if prior_status.get("status") != "failed":
        raise SystemExit(f"Refusing to resume a non-failed Stage I run: {prior_status.get('status')}")
    error = str(prior_status.get("error", ""))
    if "judge repair agent" not in error or "evidence" not in error:
        raise SystemExit("The saved failure is not the known Stage I judge evidence-schema failure.")
    if stage_j_dir.exists():
        raise SystemExit(f"Stage J output already exists; refusing to overwrite it: {stage_j_dir}")

    verification_report = read_json(verification_path)
    if verification_report.get("automated_status") != "passed":
        raise SystemExit(f"Round 4 package verification did not pass: {verification_path}")
    runtime = verification_report.get("image_build", {}).get("runtime_image", {})
    image = runtime.get("tag")
    archive = verification_report.get("image_export", {}).get("archive")
    sandbox_policy = verification_report.get("sandbox_policy", {})
    if not image or not archive or not Path(archive).is_file():
        raise SystemExit("Round 4 runtime image tag/archive is missing.")

    from infra.backends.sandbox import DockerSandbox
    from infra.calibration import JudgeReport
    from infra.pipeline_limits import agent_limits
    from stages.stage_i._judge_agent import RefinementJudgeAgent
    from stages.stage_i.refinement_loop import (
        MAX_VERIFICATION_ROUNDS,
        SOLVER_TRIALS_PER_ROUND,
        _accept_verifiable_round_without_revision,
        _copy_verification_evidence_for_judge,
        _judge_calibration_context,
        _judge_response_warnings,
        _package_evidence,
        _prompt,
        _replace,
    )

    # Reuse the saved three trials and exact Round 4 package; only rerun the judge.
    trial_summaries = read_json(round_dir / "trials.json")
    if len(trial_summaries) != SOLVER_TRIALS_PER_ROUND:
        raise SystemExit("Round 4 does not contain exactly three saved trial summaries.")
    solved_count = sum(bool(trial.get("rubric_pass")) for trial in trial_summaries)
    observed_difficulty = "hard" if solved_count == 0 else "easy" if solved_count == 3 else "moderate"

    judge_workspace = round_dir / f"judge-workspace-{args.attempt_name}"
    judge_output = round_dir / f"judge_trajectories_{args.attempt_name}"
    if judge_workspace.exists() or judge_output.exists():
        raise SystemExit("Patched Round 4 judge artifacts already exist; refusing to overwrite them.")
    judge_workspace.mkdir(parents=True)
    shutil.copytree(package, judge_workspace / "package", symlinks=True)
    trials_target = judge_workspace / "trials"
    trials_target.mkdir()
    for index in range(1, SOLVER_TRIALS_PER_ROUND + 1):
        source = round_dir / f"trial-{index}"
        target = trials_target / f"trial-{index}"
        shutil.copytree(source, target, symlinks=True)
        legacy_solver = target / "solver_trajectories"
        if legacy_solver.is_dir() and not (target / "solver").exists():
            shutil.copytree(legacy_solver, target / "solver")
    _copy_verification_evidence_for_judge(verification_path, verification_report, judge_workspace)

    evidence = _package_evidence(package)
    manifest = read_json(package / "manifest.json")
    domain = f"{manifest.get('category', '')}/{manifest.get('subcategory', '')}"
    calibration_version = manifest.get("calibration_version", "v1")
    judge_prompt = _replace(_prompt("stage_i_judge.md"), {
        "TASK_PROMPT": evidence["task_prompt"],
        "RUBRIC": json.dumps(evidence["rubric"], ensure_ascii=False),
        "TRIAL_SUMMARIES": json.dumps(trial_summaries, ensure_ascii=False),
        "SOLVED_TRIAL_COUNT": str(solved_count),
        "TRIAL_COUNT": str(SOLVER_TRIALS_PER_ROUND),
        "STAGE_J_VERIFICATION": json.dumps(verification_report, ensure_ascii=False),
        "ROUND_INDEX": "4",
        "CALIBRATION_JUDGE_CONTEXT": _judge_calibration_context(calibration_version, domain),
    })
    sandbox = DockerSandbox(
        image, Path(archive), judge_workspace, round_dir / f"judge-sandbox-{args.attempt_name}", sandbox_policy,
    )
    judge = RefinementJudgeAgent(
        judge_output, sandbox,
        max_cost_usd=float(agent_limits("I", "judge")["cost_limit_usd"]),
        progress=lambda event: print(
            f"[{event.get('stage', 'I/judge')}] {event.get('state', '')}: {event.get('message', '')}",
            flush=True,
        ),
    ).run(judge_prompt)
    if judge.get("agent_status") != "completed":
        write_json(round_dir / "judge-resume-error.json", judge)
        raise SystemExit(judge.get("error") or "Round 4 judge did not complete.")
    # Enforce the canonical report schema before any finalization or selection.
    JudgeReport.from_dict(judge.get("calibration_report"))
    warnings = _judge_response_warnings(judge)

    calibration_report = JudgeReport.from_dict(judge["calibration_report"])
    write_json(round_dir / "calibration-report.json", calibration_report.to_dict())
    judge_report_path = round_dir / "judge-report.json"
    write_json(judge_report_path, judge)
    verifiable = judge.get("verifiable") is True and not warnings
    difficulty = observed_difficulty if verifiable else None
    round_record = {
        "round": 4,
        "revision_count_before_round": 3,
        "verification": str(verification_path),
        "trials": trial_summaries,
        "verification_package_snapshot": str(stage_h.resolve()),
        "judge": str(judge_report_path),
        "judge_result": str(judge_output / "result.json"),
        "judge_transcript": judge.get("transcript"),
        "verifiable": verifiable,
        "grading_issues": judge.get("grading_issues") is True,
        "task_issues": judge.get("task_issues") is True,
        "difficulty": difficulty,
        "observed_difficulty": observed_difficulty,
        "solved_trial_count": solved_count,
        "trial_count": SOLVER_TRIALS_PER_ROUND,
        "judge_response_warnings": warnings,
        "solver_status_success_count": sum(t.get("status") == "solved" for t in trial_summaries),
        "rubric_pass_count": solved_count,
    }

    report = read_json(report_path)
    rounds = list(report.get("rounds", []))
    if any(item.get("round") == 4 for item in rounds):
        raise SystemExit("Stage I report already contains Round 4; refusing duplicate finalization.")
    rounds.append(round_record)
    report["rounds"] = rounds
    selected = select_best_version(stage_i, rounds[:-1])
    if verifiable:
        candidate = round_dir / "verifiable-candidate"
        if not candidate.exists():
            shutil.copytree(package, candidate, symlinks=True)
        current = {"round": 4, "difficulty": difficulty, "solved_trial_count": solved_count, "package": candidate}
        if selected is None or candidate_rank(difficulty) >= candidate_rank(selected["difficulty"]):
            selected = current

    if selected is None:
        disposition = "discarded_unverifiable"
    elif _accept_verifiable_round_without_revision(
        verifiable=verifiable, solved_count=solved_count, judge_response_warnings=warnings,
    ):
        disposition = "accepted_hard" if difficulty == "hard" else "accepted_moderate"
        selected = {"round": 4, "difficulty": difficulty, "solved_trial_count": solved_count,
                    "package": round_dir / "verifiable-candidate"}
    else:
        disposition = "retained_best_verifiable"

    working_package = stage_i / "working-stage-h" / "task-package"
    if selected is not None:
        if working_package.exists():
            shutil.rmtree(working_package)
        shutil.copytree(Path(selected["package"]), working_package, symlinks=True)
        report["selected_round"] = selected["round"]
        report["difficulty"] = selected["difficulty"]
        report["solved_trial_count"] = selected["solved_trial_count"]
        report["selected_task_package"] = str(working_package.resolve())
    else:
        report["selected_round"] = None
        report["difficulty"] = None
        report["solved_trial_count"] = None
        report["selected_task_package"] = None

    report.pop("error", None)
    report["status"] = disposition
    report["accepted"] = selected is not None
    report["benchmark_retained"] = selected is not None
    report["glm_solved"] = bool(selected and selected["solved_trial_count"] > 0)
    report["glm_submitted"] = any(
        trial.get("submission_mode") == "finish" for item in rounds for trial in item.get("trials", [])
    )
    report["workspace_snapshot_graded_trial_count"] = sum(
        trial.get("submission_mode") == "workspace_snapshot" for item in rounds for trial in item.get("trials", [])
    )
    report["workspace_snapshot_passed_trial_count"] = sum(
        trial.get("submission_mode") == "workspace_snapshot" and trial.get("rubric_pass")
        for item in rounds for trial in item.get("trials", [])
    )
    report["solver_status_success_count"] = sum(
        trial.get("status") == "solved" for item in rounds for trial in item.get("trials", [])
    )
    report["rubric_pass_count"] = sum(
        bool(trial.get("rubric_pass")) for item in rounds for trial in item.get("trials", [])
    )
    report["estimated_glm_solver_cost_usd"] = sum(
        float(trial.get("estimated_glm_cost_usd") or 0) for item in rounds for trial in item.get("trials", [])
    )
    report["estimated_glm_judge_cost_usd"] = sum(
        float((read_json(Path(item["judge"])).get("estimated_glm_cost_usd")) or 0)
        for item in rounds if item.get("judge") and Path(item["judge"]).is_file()
    )
    report["estimated_glm_reviser_cost_usd"] = float(report.get("estimated_glm_reviser_cost_usd") or 0)
    report["estimated_glm_total_cost_usd"] = (
        report["estimated_glm_solver_cost_usd"] + report["estimated_glm_judge_cost_usd"]
        + report["estimated_glm_reviser_cost_usd"]
    )
    report["revision_rounds_used"] = 3
    report["completed_at_utc"] = datetime.now(timezone.utc).isoformat()
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    write_json(status_path, {
        "status": disposition, "difficulty": report["difficulty"],
        "glm_solved": report["glm_solved"], "benchmark_retained": report["benchmark_retained"],
        "report": str(report_path.resolve()),
    })

    from stages.stage_j.experience_card_creation import run_experience_card_creation

    stage_j_report = run_experience_card_creation(
        stage_i, stage_j_dir, args.experience_memory,
        progress=lambda event: print(
            f"[{event.get('stage', 'J')}] {event.get('state', '')}: {event.get('message', '')}", flush=True
        ),
    )
    update_run_summaries(run_root, report_path, stage_j_report)
    print(f"Round 4 judge complete; official rubric-pass total={report['rubric_pass_count']}; "
          f"finish-mode solver successes={report['solver_status_success_count']}")
    print(f"Stage I disposition: {disposition}; selected round: {report['selected_round']}")
    print(f"Stage I report: {report_path}")
    print(f"Stage J report: {stage_j_report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
