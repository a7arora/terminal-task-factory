import json

from infra.stage_h_dependencies import apply_reviser_solver_requests
from stages.stage_i import _repair_agent as repair


def empty_plan():
    return {scope: {"dependencies": {"python": [], "os": []}} for scope in ("authoring", "solver")}


class Sandbox:
    def __init__(self):
        self.image_tag = "test-base"
        self.workspace = None
        self.report_dir = None
        self.read_only_mounts = []
        self.stopped = False

    def policy(self):
        return {}

    def start(self):
        pass

    def stop(self):
        self.stopped = True


def test_reviser_tools_rebuild_and_publish_only_solver_additions(tmp_path, monkeypatch):
    package = tmp_path / "package"
    package.mkdir()
    output = tmp_path / "reviser"
    output.mkdir()
    (package / "manifest.json").write_text(json.dumps({"environment_plan": empty_plan()}))
    original, replacement = Sandbox(), Sandbox()
    captured = []
    package_tools_type = repair._PackageTools

    def capture(*args, **kwargs):
        tools = package_tools_type(*args, **kwargs)
        captured.append(tools)
        return tools

    monkeypatch.setattr(repair, "_PackageTools", capture)
    monkeypatch.setattr(repair, "sdk_tool", lambda *args: lambda fn: fn)
    monkeypatch.setattr(repair, "prepare_authoring_image", lambda *args, **kwargs: "updated")
    monkeypatch.setattr(repair, "DockerSandbox", lambda *args, **kwargs: replacement)
    monkeypatch.setattr(repair, "check_authoring_capabilities", lambda *args: {"status": "passed"})
    agent = repair.RefinementRepairAgent(output, original)
    agent._create_package_tools(package_root=package, verifier=lambda *args: {}, transcript=[])
    tools = captured[0]
    dep = {"package": "iverilog", "version": "", "executables": ["iverilog", "vvp"]}
    tools.call("install_dependency", {"scope": "authoring", "type": "os", "dependency": dep, "reason": "Inspect"})
    assert agent.sandbox is replacement and original.stopped
    assert apply_reviser_solver_requests(empty_plan(), output) == empty_plan()
    tools.call("install_dependency", {"scope": "solver", "type": "os", "dependency": dep, "reason": "Verify"})
    agent._sync_dependencies(package)
    published = json.loads((package / "manifest.json").read_text())["environment_plan"]
    assert published["solver"]["dependencies"]["os"] == [dep]
    assert published["authoring"]["dependencies"]["os"] == []
