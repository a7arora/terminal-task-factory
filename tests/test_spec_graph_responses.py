import copy
import json
import re
from pathlib import Path

import pytest

from stages.stage_g import _validate_review, _validate_solver_information_review


def example_spec():
    root = Path(__file__).resolve().parents[1]
    b = (root / "prompts/stage_b_task_idea_generator.md").read_text()
    section = b.split("### Complete response shape", 1)[1]
    idea = json.loads(re.search(r"```json\n(.*?)\n```", section, re.S)[1])["idea"]
    f = (root / "prompts/stage_f_task_spec_builder.md").read_text()
    template = f.split("## Required response format", 1)[1]
    template = template[template.index("{\n"):].replace(
        "{{DEPENDENCY_GRAPH_JSON}}", json.dumps(idea["dependency_graph"])
    )
    spec, _ = json.JSONDecoder().raw_decode(template)
    spec["task_id"] = "sales-report"
    for field in ("category", "subcategory", "solver_must_derive", "solver_is_told"):
        spec[field] = idea[field]
    return idea, spec


def test_general_reviewer_stitches_graph_edit():
    idea, spec = example_spec()
    review = {
        "decision": "revise", "findings": [],
        "edits": [{"op": "replace", "path": "/dependency_graph/nodes/0/evidence",
                   "value": "Legacy records and the format notes", "reason": "Clarify source evidence"}],
    }
    result, metadata = _validate_review(json.dumps(review), idea, spec)
    assert result["dependency_graph"]["nodes"][0]["evidence"] == review["edits"][0]["value"]
    assert result != spec
    assert metadata["changes"][0]["location"] == "dependency_graph"


def test_information_reviewer_audits_edges():
    idea, spec = example_spec()
    review = {
        "decision": "approved", "findings": [], "edits": [], "restart_feedback": None,
        "dependency_audit": [
            {"from": e["from"], "to": e["to"], "verdict": "supported",
             "evidence": "planned files", "shortcut": "no direct answer"}
            for e in spec["dependency_graph"]["edges"]
        ],
    }
    result, _ = _validate_solver_information_review(json.dumps(review), idea, spec)
    assert result == spec
    review["dependency_audit"].pop()
    with pytest.raises(ValueError):
        _validate_solver_information_review(json.dumps(review), idea, spec)


def test_file_edits_are_stitched_without_mutating_input():
    idea, spec = example_spec()
    original = copy.deepcopy(spec)
    review = {"decision": "revise", "findings": [], "edits": [
        {"op": "replace", "path": "/environment_plan/files/purpose", "match": {"path": spec["environment_plan"]["files"][0]["path"]}, "value": "Input records", "reason": "Clarify role"},
        {"op": "add", "path": "/environment_plan/files/-", "value": {
            "path": "data/format.txt", "purpose": "Format notes", "contents_or_generation_notes": "Record fields"
        }, "reason": "Supply format"},
    ]}
    result, metadata = _validate_review(json.dumps(review), idea, spec)
    assert spec == original
    assert result["environment_plan"]["files"][0]["purpose"] == "Input records"
    assert result["environment_plan"]["files"][-1]["path"] == "data/format.txt"
    assert len(metadata["changes"]) == 2


@pytest.mark.parametrize("edit", [
    {"op": "replace", "path": "/solver_is_told/0", "value": "changed", "reason": "test"},
    {"op": "replace", "path": "/environment_plan/files/999/purpose", "value": "x", "reason": "test"},
    {"op": "remove", "path": "/title", "value": "x", "reason": "test"},
    {"op": "replace", "path": "/missing", "value": "x", "reason": "test"},
])
def test_invalid_edits_rejected(edit):
    idea, spec = example_spec()
    with pytest.raises(ValueError):
        _validate_review(json.dumps({"decision": "revise", "findings": [], "edits": [edit]}), idea, spec)


def test_stitched_spec_still_validated():
    idea, spec = example_spec()
    edit = {"op": "replace", "path": "/environment_plan/network_access", "value": "false", "reason": "test"}
    with pytest.raises(ValueError, match="network_access"):
        _validate_review(json.dumps({"decision": "revise", "findings": [], "edits": [edit]}), idea, spec)


def test_file_matching_survives_removal_and_rename():
    idea, spec = example_spec()
    files = spec["environment_plan"]["files"]
    # Use an independent fixture list with predictable paths.
    files[:] = [{"path": p, "purpose": p, "contents_or_generation_notes": p}
                for p in ("a", "b", "c")]
    edits = [
        {"op": "remove", "path": "/environment_plan/files", "match": {"path": "a"}, "reason": "Redundant"},
        {"op": "replace", "path": "/environment_plan/files/purpose", "match": {"path": "c"}, "value": "Updated", "reason": "Clarify"},
        {"op": "replace", "path": "/environment_plan/files/path", "match": {"path": "c"}, "value": "renamed", "reason": "Rename"},
    ]
    result, _ = _validate_review(json.dumps({"decision": "revise", "findings": [], "edits": edits}), idea, spec)
    assert [f["path"] for f in result["environment_plan"]["files"]] == ["b", "renamed"]
    assert result["environment_plan"]["files"][1]["purpose"] == "Updated"
    assert len(files) == 3


@pytest.mark.parametrize("edit", [
    {"op": "remove", "path": "/environment_plan/files", "match": {"path": "missing"}, "reason": "test"},
    {"op": "remove", "path": "/environment_plan/files/0", "reason": "test"},
])
def test_invalid_file_targets_rejected(edit):
    idea, spec = example_spec()
    with pytest.raises(ValueError):
        _validate_review(json.dumps({"decision": "revise", "findings": [], "edits": [edit]}), idea, spec)
