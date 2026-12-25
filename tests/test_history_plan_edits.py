import pytest
import shlex

from stages.history_plan import validate_history_plan
from stages.stage_g_edits import apply_spec_edits
from stages.stage_h._generation_claude import _check_authored_history


def test_review_can_add_replace_and_remove_history_plan():
    plan = {"commits": [{"subject": "Update behavior", "changes": "Update trainer.py."}]}
    spec, changes = apply_spec_edits({"title": "Example"}, [
        {"op": "add", "path": "/history_plan", "value": plan, "reason": "Record the change."}
    ])
    validate_history_plan(spec["history_plan"], {"owner_and_name": "owner/repo"})
    revised, _ = apply_spec_edits(spec, [
        {"op": "replace", "path": "/history_plan", "value": None, "reason": "No authored history needed."}
    ])
    assert revised["history_plan"] is None
    removed, _ = apply_spec_edits(spec, [
        {"op": "remove", "path": "/history_plan", "reason": "No authored history needed."}
    ])
    assert "history_plan" not in removed
    assert changes[0]["location"] == "history_plan"


def test_invalid_commit_subjects_still_rejected():
    with pytest.raises(ValueError, match="single trimmed line"):
        validate_history_plan({"commits": [{"subject": "A\nB", "changes": "Edit file."}]}, {"owner_and_name": "o/r"})


def test_upstream_history_check_anchors_to_pinned_revision():
    class Sandbox:
        def execute(self, command, timeout):
            args = shlex.split(command)
            assert args[:2] == ["python", "-c"]
            compile(args[2], "<history-check>", "exec")
            assert "a" * 40 in args[2]
            assert "authored commits must directly extend pinned revision" in args[2]
            return {"returncode": 0}

    plan = {"commits": [{"subject": "Change behavior", "changes": "Update trainer.py."}]}
    assert _check_authored_history(Sandbox(), plan, {"pinned_commit_sha": "a" * 40}) == []
