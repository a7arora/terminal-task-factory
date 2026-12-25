import pytest

from infra.json_validation import (
    JSONValidationError, require_fields, require_nonempty_string,
    require_string_array, require_type,
)
from stages.idea_dependency_graph import validate_dependency_graph


def test_reports_missing_and_extra_fields_together():
    with pytest.raises(JSONValidationError) as error:
        require_fields({"thoughts": []}, {"blockers"}, "review")
    assert str(error.value) == "review: missing field: blockers; extra field: thoughts"


@pytest.mark.parametrize(("value", "actual"), [(None, "null"), ({}, "object"), (True, "boolean"), (3, "number")])
def test_type_diagnostics(value, actual):
    with pytest.raises(JSONValidationError, match=f"expected array, got {actual}"):
        require_type(value, "array", "items[0]")


def test_string_array_identifies_bad_item():
    with pytest.raises(JSONValidationError, match=r"claims\[1\]: expected string, got array"):
        require_string_array(["valid", []], "claims")


def test_empty_string_has_location():
    with pytest.raises(JSONValidationError, match="entry.name: expected a non-empty string"):
        require_nonempty_string(" ", "entry.name")


def test_graph_reports_nested_missing_and_extra_fields():
    graph = {
        "nodes": [{"id": "a", "result": "result", "thoughts": "extra"}] * 4,
        "edges": [], "goal_id": "a", "depth_rationale": "depth",
    }
    with pytest.raises(JSONValidationError) as error:
        validate_dependency_graph(graph)
    assert str(error.value) == "dependency_graph.nodes[0]: missing field: evidence; extra field: thoughts"
