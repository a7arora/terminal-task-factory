import json

import pytest

from infra.operator_tools import (
    available_operators, call_operator_tool, operator_tool_definitions,
)


@pytest.mark.parametrize("category", ["Software", "Science", "ML", "Operations", "Hardware", "Media"])
def test_category_scoped_catalog(category):
    output, metadata = call_operator_tool(category, "list_operators", {})
    listing = json.loads(output)["operators"]
    assert metadata["server"] == "local_operators"
    assert len(listing) == 19
    assert all(set(item) == {"id", "name", "summary"} for item in listing)
    full = available_operators(category)
    assert sum(item["category"] == "rst_core" for item in full) == 10
    assert sum(item["category"] == "evolution_agent" for item in full) == 6
    assert all(item["category"] in {"rst_core", "evolution_agent", category.casefold()} for item in full)
    for item in listing:
        for name in (item["id"], item["name"]):
            result, _ = call_operator_tool(category, "get_operator", {"name": name})
            assert json.loads(result) == next(op for op in full if op["id"] == item["id"])


def test_cross_category_and_unknown_requests_rejected():
    foreign = next(op for op in available_operators("Media") if op["category"] == "media")
    with pytest.raises(ValueError):
        call_operator_tool("Software", "get_operator", {"name": foreign["id"]})
    with pytest.raises(ValueError):
        call_operator_tool("Software", "list_operators", {"category": "Media"})
    with pytest.raises(ValueError):
        call_operator_tool("Software", "get_operator", {"name": "missing"})


@pytest.mark.parametrize("category", [None, "", "unknown", "rst_core", "evolution_agent", "Security"])
def test_unsupported_categories_have_no_tools(category):
    assert operator_tool_definitions(category) == []
    with pytest.raises(ValueError):
        call_operator_tool(category, "list_operators", {})


def test_tool_schemas_are_host_scoped():
    definitions = operator_tool_definitions(" software ")
    assert [d["name"] for d in definitions] == ["list_operators", "get_operator"]
    assert definitions[1]["input_schema"]["required"] == ["name"]


@pytest.mark.parametrize("role", ["B", "F", "G", "G_information", "H", "I_judge", "I_reviser"])
def test_guidance_describes_calls_for_supported_roles(role):
    from infra.operator_tools import operator_guidance

    guidance = operator_guidance("Software", role)
    assert "list_operators()" in guidance
    assert "get_operator(name)" in guidance
    assert "a few" in guidance
    assert operator_guidance("unknown", role) == ""


def test_judge_and_reviser_have_distinct_guidance():
    from infra.operator_tools import operator_guidance

    assert "recommend specific" in operator_guidance("Media", "I_judge")
    assert "select and implement" in operator_guidance("Media", "I_reviser")


def test_stage_b_guidance_requires_broad_operator_review():
    from infra.operator_tools import operator_guidance

    guidance = operator_guidance("Software", "B")
    assert "at least five distinct operators" in guidance
    assert "did not initially interest you" in guidance
    assert "multiple diverse, complementary operators" in guidance
