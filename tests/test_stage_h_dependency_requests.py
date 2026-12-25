import pytest

from infra.stage_h_dependencies import DependencyRequests, effective_environment_plan, MAX_REQUESTS
from stages.stage_h._generation_claude import _PackageTools


def plan():
    return {scope: {"dependencies": {"python": [], "os": []}} for scope in ("authoring", "solver")}


def request(scope="both"):
    return {"scope": scope, "type": "os", "reason": "Simulation requires it",
            "dependency": {"package": "iverilog", "version": "", "executables": ["iverilog", "vvp"]}}


def test_request_rebuilds_and_persists_scopes(tmp_path):
    tools = _PackageTools(tmp_path / "package", {}, lambda _: None, None)
    tools.dependency_requests = DependencyRequests(plan(), tmp_path)
    builds = []
    tools.rebuild_authoring = builds.append
    assert tools.call("install_dependency", request())["status"] == "added"
    assert len(builds) == 1
    effective = effective_environment_plan(plan(), tmp_path)
    assert effective["authoring"]["dependencies"]["os"] == effective["solver"]["dependencies"]["os"]
    assert tools.call("install_dependency", request())["status"] == "already_declared"
    assert tools.dependency_requests.attempts() == 1
    assert tools.call("inspect_dependencies", {})["requests"][0]["reason"] == "Simulation requires it"


def test_failed_rebuild_keeps_previous_plan_and_counts_attempt(tmp_path):
    tools = _PackageTools(tmp_path / "package", {}, lambda _: None, None)
    tools.dependency_requests = DependencyRequests(plan(), tmp_path)

    def fail(_):
        raise RuntimeError("build failed")

    tools.rebuild_authoring = fail
    with pytest.raises(RuntimeError, match="build failed"):
        tools.call("install_dependency", request("authoring"))
    assert effective_environment_plan(plan(), tmp_path) == plan()
    assert tools.dependency_requests.attempts() == 1


def test_solver_request_defers_build_and_limit_includes_failures(tmp_path):
    tools = _PackageTools(tmp_path / "package", {}, lambda _: None, None)
    tools.dependency_requests = DependencyRequests(plan(), tmp_path)
    tools.rebuild_authoring = lambda _: pytest.fail("solver request rebuilt authoring")
    result = tools.call("install_dependency", request("solver"))
    assert result["solver_installation"] == "on verification"
    for _ in range(MAX_REQUESTS - 1):
        tools.dependency_requests.record_attempt()
    other = request("solver")
    other["dependency"] = {"package": "make", "version": "", "executables": ["make"]}
    with pytest.raises(ValueError, match="limit"):
        tools.call("install_dependency", other)


def test_invalid_and_conflicting_requests_rejected(tmp_path):
    manager = DependencyRequests(plan(), tmp_path)
    bad = request()
    bad["dependency"]["package"] = "iverilog;echo"
    with pytest.raises(ValueError):
        manager.propose(bad["scope"], bad["type"], bad["dependency"], bad["reason"])
    dep = {"package": "numpy", "version": "1.26.4", "imports": ["numpy"], "executables": []}
    proposal = manager.propose("authoring", "python", dep, "Needed for fixture generation")
    manager.record_attempt()
    manager.commit(proposal)
    with pytest.raises(ValueError, match="conflicting"):
        manager.propose("authoring", "python", {**dep, "version": "2.0.0"}, "Different version")


def test_authoring_rebuild_swaps_sandbox_only_after_check(tmp_path, monkeypatch):
    from stages.stage_h import _generation_claude as generation

    class Sandbox:
        def __init__(self):
            self.started = False
            self.stopped = False

        def start(self):
            self.started = True

        def stop(self):
            self.stopped = True

    old, new = Sandbox(), Sandbox()
    tools = _PackageTools(tmp_path / "package", {}, lambda _: None, None, old)
    monkeypatch.setattr(generation, "prepare_authoring_image", lambda profile, repo: "test-image")
    monkeypatch.setattr(generation, "_make_authoring_sandbox", lambda *args: new)
    monkeypatch.setattr(generation, "check_authoring_capabilities", lambda *args: {"status": "passed"})
    generation._configure_dependency_tools(tools, {"environment_plan": plan()}, tmp_path, None)
    tools.call("install_dependency", request("authoring"))
    assert tools.sandbox is new and new.started and old.stopped


def test_authoring_check_failure_keeps_original_sandbox(tmp_path, monkeypatch):
    from stages.stage_h import _generation_claude as generation

    class Sandbox:
        stopped = False

        def start(self):
            pass

        def stop(self):
            self.stopped = True

    old, new = Sandbox(), Sandbox()
    tools = _PackageTools(tmp_path / "package", {}, lambda _: None, None, old)
    monkeypatch.setattr(generation, "prepare_authoring_image", lambda profile, repo: "test-image")
    monkeypatch.setattr(generation, "_make_authoring_sandbox", lambda *args: new)

    def fail(*args):
        raise RuntimeError("missing command")

    monkeypatch.setattr(generation, "check_authoring_capabilities", fail)
    generation._configure_dependency_tools(tools, {"environment_plan": plan()}, tmp_path, None)
    with pytest.raises(RuntimeError, match="missing command"):
        tools.call("install_dependency", request("authoring"))
    assert tools.sandbox is old and not old.stopped and new.stopped
