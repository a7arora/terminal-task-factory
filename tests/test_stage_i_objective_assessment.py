import json

import pytest

from stages.stage_i._judge_agent import _require_object
from stages.stage_i.objective_assessment import (
    substantive_solve_count, validate_objective_assessments,
)
from test_stage_i_verification_access import _valid_judgment


def test_objective_count_uses_judge_status_not_grader_results():
    judgment = _valid_judgment()
    assert substantive_solve_count(judgment["objective_assessments"]) == 3
    judgment["objective_assessments"][1]["status"] = "not_solved"
    assert substantive_solve_count(judgment["objective_assessments"]) == 2
    assert _require_object(json.dumps(judgment)) == judgment


@pytest.mark.parametrize("mutation", [
    lambda a: a.pop(),
    lambda a: a[1].update(trial_index=1),
    lambda a: a[0].update(trial_index=True),
    lambda a: a[0].update(status="passed"),
    lambda a: a[0].update(evidence=[]),
    lambda a: a[0].update(evidence=[{"source": "", "reference": "x", "quote_or_value": "x"}]),
])
def test_invalid_objective_assessments_rejected(mutation):
    assessments = _valid_judgment()["objective_assessments"]
    mutation(assessments)
    with pytest.raises(ValueError):
        validate_objective_assessments(assessments)


def test_indeterminate_requires_review_before_routing():
    assessments = _valid_judgment()["objective_assessments"]
    assessments[0]["status"] = "indeterminate"
    validate_objective_assessments(assessments)
    with pytest.raises(ValueError, match="indeterminate"):
        substantive_solve_count(assessments)


@pytest.mark.parametrize("summary", [None, "", "  ", [], {}, 3])
def test_difficulty_summary_requires_nonempty_string(summary):
    judgment = _valid_judgment()
    judgment["difficulty_findings_summary"] = summary
    with pytest.raises(ValueError, match="difficulty_findings_summary"):
        _require_object(json.dumps(judgment))


def test_difficulty_summary_required_even_when_unverifiable():
    judgment = _valid_judgment()
    judgment.update(verifiable=False, grading_issues=True)
    del judgment["difficulty_findings_summary"]
    with pytest.raises(ValueError, match="missing field: difficulty_findings_summary"):
        _require_object(json.dumps(judgment))
