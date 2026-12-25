import json
import asyncio
from pathlib import Path

import pytest

from infra.async_bridge import run_async_sync
from stages.stage_i._judge_agent import _parse_or_repair_judgment, _require_object
from stages.stage_i._repair_agent import RefinementRepairAgent
from infra.calibration import CALIBRATION_CHECKS
from stages.stage_i.refinement_loop import (
    MAX_VERIFICATION_ROUNDS,
    ROUND_TRANSITION_WAIT_SECONDS,
    _copy_verification_evidence_for_judge,
    _accept_verifiable_round_without_revision,
    _should_start_new_idea,
    _judge_response_warnings,
    _wait_before_next_round,
)


def _calibration_report():
    return {
        "summary": "No calibrated defects found.",
        "checks": [{
            "check_id": check_id,
            "tier": tier,
            "passed": True,
            "evidence": "No defect observed.",
            "target_artifact": "instruction",
        } for check_id, tier in CALIBRATION_CHECKS.items()],
    }


def _objective_assessments():
    return [{"trial_index": i, "status": "solved", "evidence": [{
        "source": f"trial-{i}/deliverable", "reference": "final artifact",
        "quote_or_value": "Objective satisfied.",
    }]} for i in range(1, 4)]


def _valid_judgment():
    return {
        "difficulty_findings_summary": "All three solved the objective; traces show straightforward completion.",
        "objective_assessments": _objective_assessments(),
        "verifiable": True,
        "grading_issues": False,
        "task_issues": False,
        "summary": "The package is verifiable.",
        "calibration_report": _calibration_report(),
        "verifiability_findings": [],
        "difficulty_findings": [{
            "summary": "The observed solve required the intended reasoning.",
            "evidence": [{
                "source": "trial-1/timeline.md",
                "reference": "step 3",
                "quote_or_value": "The solver reconstructed the required mapping.",
            }],
        }],
        "next_action": "revise_current",
        "new_idea_brief": "",
        "revision_brief": "",
    }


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
        "difficulty_findings_summary": "All three solved the objective; traces show straightforward completion.",
        "objective_assessments": _objective_assessments(),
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
        "next_action": "revise_current",
        "new_idea_brief": "",
        "calibration_report": _calibration_report(),
    }

    assert _judge_response_warnings(judge_result) == []
    assert judge_result["revision_brief"]


def test_round_two_keeps_current_idea_when_judge_requests_revision():
    assert not _should_start_new_idea(round_index=2, next_action="revise_current")


@pytest.mark.parametrize("round_index", [1, 2, 3])
def test_judge_can_request_a_new_idea_after_rounds_one_through_three(round_index):
    assert _should_start_new_idea(
        round_index=round_index, next_action="new_idea",
    )


def test_round_four_new_idea_recommendation_does_not_start_another_round():
    assert not _should_start_new_idea(
        round_index=4, next_action="new_idea",
    )


def test_judge_schema_has_no_potential_difficulty_improvements_field():
    value = _valid_judgment()

    assert _require_object(json.dumps(value)) == value

    value["potential_difficulty_improvements"] = []
    with pytest.raises(ValueError, match="(missing|extra) field"):
        _require_object(json.dumps(value))


def test_judge_schema_requires_and_validates_next_action_fields():
    value = _valid_judgment()
    assert _require_object(json.dumps(value)) == value

    missing = dict(value)
    del missing["new_idea_brief"]
    with pytest.raises(ValueError, match="(missing|extra) field"):
        _require_object(json.dumps(missing))

    invalid_action = dict(value, next_action="pivot")
    with pytest.raises(ValueError, match="expected one of"):
        _require_object(json.dumps(invalid_action))

    empty_new_idea = dict(value, next_action="new_idea", new_idea_brief="  ")
    with pytest.raises(ValueError, match="non-empty when next_action"):
        _require_object(json.dumps(empty_new_idea))


def test_judge_schema_rejects_empty_calibration_checks():
    value = _valid_judgment()
    value["calibration_report"]["checks"] = []

    with pytest.raises(ValueError, match="non-empty array"):
        _require_object(json.dumps(value))


@pytest.mark.parametrize("invalid_kind", ["missing_field", "empty_checks"])
def test_parseable_but_schema_invalid_judgment_is_sent_to_json_repair(tmp_path, monkeypatch, invalid_kind):
    calls = []

    async def fake_repair_json_output(**kwargs):
        calls.append(kwargs)
        repaired = json.dumps(_valid_judgment())
        validated = kwargs["validator"](repaired)
        return repaired, validated, {"status": "repaired"}

    monkeypatch.setattr("stages.stage_i._judge_agent.repair_json_output", fake_repair_json_output)
    invalid = _valid_judgment()
    if invalid_kind == "missing_field":
        del invalid["revision_brief"]
        error_fragment = "missing field: revision_brief"
    else:
        invalid["calibration_report"]["checks"] = []
        error_fragment = "non-empty array"

    repaired_text, judgment, metadata = asyncio.run(_parse_or_repair_judgment(
        "original judge prompt", json.dumps(invalid), tmp_path / "json-repair-agent"
    ))

    assert len(calls) == 1
    assert error_fragment in calls[0]["validation_error"]
    assert _require_object(repaired_text) == judgment
    assert metadata == {"status": "repaired"}


def test_stage_i_judge_prompt_never_uses_empty_checks_example():
    prompt_path = Path(__file__).resolve().parents[1] / "prompts" / "stage_i_judge.md"
    prompt = prompt_path.read_text(encoding="utf-8")

    assert '"checks": []' not in prompt
    assert "Never return `checks: []`" in prompt
    for check_id in CALIBRATION_CHECKS:
        assert f'"check_id": "{check_id}"' in prompt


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
