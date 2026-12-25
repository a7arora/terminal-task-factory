import pytest

from infra.dependency_plan import parse_environment_plan
from infra.json_validation import validate_response_schema
from stages.response_schemas import SPEC
from stages.stage_f import _validate_spec
from test_spec_graph_responses import example_spec


def test_scoped_dependencies_allow_overlap_and_empty_sections():
    idea, spec = example_spec()
    shared = {"package": "iverilog", "version": "", "executables": ["iverilog", "vvp"]}
    spec["environment_plan"]["authoring"]["dependencies"] = {
        "python": [{"package": "PyYAML", "version": "6.0.2", "imports": ["yaml"], "executables": []}],
        "os": [shared],
    }
    spec["environment_plan"]["solver"]["dependencies"] = {"python": [], "os": [shared]}
    validate_response_schema(spec, SPEC)
    _validate_spec(spec, idea)
    plan = parse_environment_plan(spec["environment_plan"])
    assert plan["authoring"]["pip"] == ["PyYAML==6.0.2"]
    assert plan["solver"]["executables"] == ["iverilog", "vvp"]
    assert plan["solver"]["pip"] == []


def test_all_dependency_arrays_may_be_empty():
    idea, spec = example_spec()
    for scope in ("authoring", "solver"):
        spec["environment_plan"][scope]["dependencies"] = {"python": [], "os": []}
    validate_response_schema(spec, SPEC)
    _validate_spec(spec, idea)


@pytest.mark.parametrize("dependencies", [
    [], ["numpy"], {"python": []}, {"os": []}, {"python": None, "os": []},
    {"python": ["numpy"], "os": []},
    {"python": [{"package": "numpy", "version": "", "imports": ["numpy"], "executables": []}], "os": []},
    {"python": [], "os": [{"package": "gcc;echo", "version": "", "executables": []}]},
])
@pytest.mark.parametrize("scope", ["authoring", "solver"])
def test_invalid_dependency_plans_rejected(scope, dependencies):
    idea, spec = example_spec()
    spec["environment_plan"][scope]["dependencies"] = dependencies
    with pytest.raises(ValueError):
        _validate_spec(spec, idea)


def test_legacy_dependency_list_is_rejected():
    idea, spec = example_spec()
    env = spec["environment_plan"]
    del env["authoring"], env["solver"]
    env["dependencies"] = ["gcc"]
    with pytest.raises(ValueError):
        _validate_spec(spec, idea)
