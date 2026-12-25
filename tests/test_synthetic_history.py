import pytest

from infra.stage_h_environment import task_authoring_profile, prepare_authoring_image
from stages.history_plan import validate_history_plan
from stages.response_schemas import HISTORY_PLAN
from infra.json_validation import validate_response_schema
from stages.stage_h._generation_claude import _check_authored_history


PLAN = {"commits": [
    {"subject": "Initial implementation", "changes": "Implement priority scheduling."},
    {"subject": "Refactor scheduling", "changes": "Remove priority handling in the refactor."},
]}


def test_history_plan_supports_upstream_and_self_contained():
    validate_history_plan(None, {"owner_and_name": "owner/repo"})
    validate_response_schema(PLAN, HISTORY_PLAN)
    validate_history_plan(PLAN)
    validate_history_plan(PLAN, {"owner_and_name": "owner/repo"})
    validate_history_plan({"commits": PLAN["commits"][:1]}, {"owner_and_name": "owner/repo"})
    with pytest.raises(ValueError, match="at least 2"):
        validate_history_plan({"commits": PLAN["commits"][:1]})
    with pytest.raises(ValueError, match="unique"):
        validate_history_plan({"commits": [PLAN["commits"][0]] * 2})


def test_git_is_provisioned_only_when_requested(tmp_path, monkeypatch):
    assert task_authoring_profile(None) == {}
    profile = task_authoring_profile(None, PLAN)
    assert profile["required_executables"] == ["git"]
    builds = []

    def build(command, **kwargs):
        from pathlib import Path
        builds.append((Path(command[-1]) / "Dockerfile").read_text())
        return type("Result", (), {"returncode": 0, "stderr": ""})()

    monkeypatch.setattr("infra.stage_h_environment.subprocess.run", build)
    prepare_authoring_image(profile, tmp_path)
    assert "install -y --no-install-recommends git" in builds[0]
    upstream = task_authoring_profile({"owner_and_name": "owner/repo"}, PLAN)
    assert upstream["include_git_history"] is True
    assert "git" in upstream["required_executables"]


def test_history_check_requires_successful_sandbox_validation():
    class Sandbox:
        def execute(self, command, timeout):
            assert "Initial implementation" in command
            return {"returncode": 1, "stderr": "missing .git directory"}

    assert _check_authored_history(Sandbox(), None) == []
    assert "missing .git directory" in _check_authored_history(Sandbox(), PLAN)[0]
