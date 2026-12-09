import json
import asyncio

import pytest

from infra.async_bridge import run_async_sync
from stages.stage_i._judge_agent import _require_object
from stages.stage_i._repair_agent import RefinementRepairAgent
from stages.stage_i.refinement_loop import (
    MAX_VERIFICATION_ROUNDS,
    ROUND_TRANSITION_WAIT_SECONDS,
    _copy_verification_evidence_for_judge,
    _accept_verifiable_round_without_revision,
    _judge_response_warnings,
    _wait_before_next_round,
)


def test_judge_workspace_gets_full_report_and_compact_summary(tmp_path):
    source_dir = tmp_path / "verification"
    source_dir.mkdir()
    report_path = source_dir / "report.json"
    markdown_path = source_dir / "report.md"
    report = {"status": "failed", "details": "x" * 7000}
    report_path.write_text(json.dumps(report), encoding="utf-8")
    markdown_path.write_text("# Full report\nDetails\n", encoding="utf-8")
    judge_workspace = tmp_path / "judge-workspace"

    _copy_verification_evidence_for_judge(report_path, report, judge_workspace)

    full_report = json.loads((judge_workspace / "stage-i-verification.json").read_text())
    summary = json.loads(
        (judge_workspace / "stage-i-verification-summary.json").read_text()
    )
    assert full_report["details"] == report["details"]
    assert "...[truncated in model review context]" in summary["details"]
    assert (judge_workspace / "stage-i-verification.md").read_text() == "# Full report\nDetails\n"


def test_round_transitions_wait_configured_time_before_next_verification():
    assert MAX_VERIFICATION_ROUNDS == 4

    for completed_round in range(1, MAX_VERIFICATION_ROUNDS):
        sleeps = []
        events = []

        _wait_before_next_round(
            completed_round,
            events.append,
            sleep=sleeps.append,
        )

        assert sleeps == [ROUND_TRANSITION_WAIT_SECONDS]
        assert events[0]["state"] == "waiting"
        assert f"Round {completed_round + 1} package verification" in events[0]["message"]


def test_revision_brief_is_not_filtered_based_on_solver_pass_count():
    judge_result = {
        "verifiable": True,
        "grading_issues": False,
        "task_issues": False,
        "summary": "The package is verifiable.",
        "verifiability_findings": [],
        "difficulty_findings": [{
            "summary": "The agents missed a valid edge case.",
            "evidence": [{
                "source": "trial-1/timeline.md",
                "reference": "step 12",
                "quote_or_value": "The agent only ran the pipeline once.",
            }],
        }],
        "revision_brief": "Consider requiring an idempotent rerun under the observed retry condition.",
    }

    assert _judge_response_warnings(judge_result) == []
    assert judge_result["revision_brief"]


@pytest.mark.parametrize("solved_count", [0, 1, 2])
def test_verifiable_task_below_three_passes_is_accepted_without_revision(solved_count):
    assert _accept_verifiable_round_without_revision(
        verifiable=True,
        solved_count=solved_count,
        judge_response_warnings=[],
    )


def test_zero_passes_require_revision_only_when_verifiability_is_not_established():
    assert not _accept_verifiable_round_without_revision(
        verifiable=False,
        solved_count=0,
        judge_response_warnings=[],
    )
    assert not _accept_verifiable_round_without_revision(
        verifiable=True,
        solved_count=0,
        judge_response_warnings=["Judge response is incomplete."],
    )
    assert not _accept_verifiable_round_without_revision(
        verifiable=True,
        solved_count=3,
        judge_response_warnings=[],
    )


def test_judge_schema_has_no_potential_difficulty_improvements_field():
    value = {
        "verifiable": True,
        "grading_issues": False,
        "task_issues": False,
        "summary": "The package is verifiable.",
        "verifiability_findings": [],
        "difficulty_findings": [{
            "summary": "The agent recovered after an ineffective first attempt.",
            "evidence": [{
                "source": "trial-1/timeline.md",
                "reference": "step 2",
                "quote_or_value": "The agent inspected the input schema.",
            }],
        }],
        "revision_brief": "A trace-supported hardening proposal.",
    }

    assert _require_object(json.dumps(value)) == value

    value["potential_difficulty_improvements"] = []
    with pytest.raises(ValueError, match="exactly these fields"):
        _require_object(json.dumps(value))


def test_reviser_has_cost_cap_but_no_overall_time_cap(tmp_path):
    agent = RefinementRepairAgent(tmp_path, sandbox=object())

    assert agent.max_cost_usd == 1.0
    assert agent.timeout_seconds is None


def test_async_bridge_supports_waiting_without_a_wall_clock_timeout():
    async def call_from_running_loop():
        return run_async_sync(
            lambda: asyncio.sleep(0, result="finished"),
            timeout_seconds=None,
        )

    assert asyncio.run(call_from_running_loop()) == "finished"
