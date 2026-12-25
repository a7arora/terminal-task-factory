import copy
import json

import pytest

from stages.stage_c import _validate_review_text


@pytest.fixture
def idea():
    return {
        "category": "Software", "subcategory": "Algorithms", "title": "Example",
        "repository_selection": None, "scenario": "Scenario", "objective": "Objective",
        "core_challenge": "Challenge", "environment_sketch": "Environment",
        "expected_deliverable": "Deliverable", "verification_approach": "Verification",
        "difficulty_rationale": "Difficulty", "feasibility_rationale": "Feasibility",
        "solver_must_derive": ["Derive"], "solver_is_told": ["Told"], "risks": ["Risk"],
        "dependency_graph": {
            "nodes": [{"id": "a", "result": "A", "evidence": "Evidence"}],
            "edges": [], "goal_id": "a", "depth_rationale": "Depth",
        },
    }


def review(decision="continue", edits=None, feedback=None):
    return {"decision": decision, "reasoning": ["Review"], "edits": edits or [],
            "dependency_audit": [], "unresolved_risks": [], "restart_feedback": feedback}


def test_stitches_only_changed_fields_without_mutating_input(idea):
    original = copy.deepcopy(idea)
    edits = [{"field": "objective", "value": "Clear objective", "reason": "Clarify"},
             {"field": "risks", "value": ["Risk", "Another risk"], "reason": "Record risk"}]
    result = _validate_review_text(json.dumps(review("edit", edits)), idea)
    assert idea == original
    assert result["edited_idea"] == {**original, "objective": "Clear objective", "risks": ["Risk", "Another risk"]}
    assert len(result["changes"]) == 2


def test_continue_and_restart(idea):
    assert _validate_review_text(json.dumps(review()), idea)["edited_idea"] == idea
    result = _validate_review_text(json.dumps(review("restart", feedback="Clarify scope")), idea)
    assert result["edited_idea"] is None
    with pytest.raises(ValueError):
        _validate_review_text(json.dumps(review("restart")), idea)
    with pytest.raises(ValueError):
        _validate_review_text(json.dumps(review("edit")), idea)


@pytest.mark.parametrize("field", ["category", "dependency_graph", "solver_must_derive",
                                   "repository_selection", "solver_is_told", "unknown", "objective/nested"])
def test_fixed_or_unknown_fields_rejected(idea, field):
    edit = {"field": field, "value": "changed", "reason": "Change"}
    with pytest.raises(ValueError):
        _validate_review_text(json.dumps(review("edit", [edit])), idea)


def test_invalid_stitched_schema_and_extra_response_field_rejected(idea):
    edit = {"field": "objective", "value": None, "reason": "Change"}
    with pytest.raises(ValueError):
        _validate_review_text(json.dumps(review("edit", [edit])), idea)
    with pytest.raises(ValueError):
        _validate_review_text(json.dumps({**review(), "edited_idea": idea}), idea)


def test_duplicate_unchanged_and_extra_edit_fields_rejected(idea):
    edit = {"field": "objective", "value": "Changed", "reason": "Clarify"}
    for edits in ([edit, edit], [{**edit, "value": idea["objective"]}], [{**edit, "op": "replace"}]):
        with pytest.raises(ValueError):
            _validate_review_text(json.dumps(review("edit", edits)), idea)
