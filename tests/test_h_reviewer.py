import json

import pytest

from stages.stage_h.h_reviewer import validate_review
from infra.pipeline_limits import agent_limits, model_token_limit


def review():
    return {
        "changes": {"status": "unchanged", "items": [], "blocker": None},
        "preservation": {
            "solver_must_derive": "Evidence remains available.",
            "solver_is_told": "Context remains available.",
            "dependency_graph": "All edges remain supported.",
            "information_boundary": "Combined clues were reviewed.",
        },
    }


def test_valid_review_and_limits():
    assert validate_review(json.dumps(review())) == review()
    limits = agent_limits("H", "h_reviewer")
    assert limits["cost_limit_usd"] == 0.875
    assert limits["retry_additional_cost_usd"] == [0.15, 0.0]
    assert model_token_limit("H", "h_reviewer") == model_token_limit("H", "task_package_generation")


def test_blocked_requires_reason():
    value = review()
    value["changes"]["status"] = "blocked"
    with pytest.raises(ValueError, match="blocked requires"):
        validate_review(json.dumps(value))
    value["changes"]["blocker"] = "Redesign required."
    assert validate_review(json.dumps(value))["changes"]["status"] == "blocked"


def test_rejects_extra_fields_and_inconsistent_edits():
    value = review()
    value["extra"] = True
    with pytest.raises(ValueError):
        validate_review(json.dumps(value))
    del value["extra"]
    value["changes"]["status"] = "changed"
    with pytest.raises(ValueError):
        validate_review(json.dumps(value))


def test_review_accepts_fenced_json_with_prose():
    text = "Review complete.\n```json\n" + json.dumps(review()) + "\n```"
    assert validate_review(text) == review()


def test_review_rejects_ambiguous_json():
    text = json.dumps(review()) + "\n" + json.dumps(review())
    with pytest.raises(ValueError):
        validate_review(text)
