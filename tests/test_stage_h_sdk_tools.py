import json

from stages.stage_h._generation_claude import (
    _PackageTools,
    _make_authoring_sandbox,
    _package_tool_definitions,
    _stage_h_prompt,
)
from stages.stage_h.task_package_generation import _make_runtime_verifier


def test_stage_h_package_tools_are_exposed_through_the_sdk_agent():
    tools = _package_tool_definitions()
    names = {tool["name"] for tool in tools}

    assert {
        "write_task_file",
        "write_task_files",
        "read_task_file",
        "list_task_files",
        "run_preflight",
        "verify_package",
        "code_exec",
        "delete_task_file",
        "get_transferable_lessons",
        "get_random_transferable_lessons",
    } <= names
    assert all(tool["input_schema"]["type"] == "object" for tool in tools)
    assert "save_design_manifest" not in names
    code_exec = next(tool for tool in tools if tool["name"] == "code_exec")
    assert code_exec["input_schema"]["required"] == ["cmd"]


def test_stage_h_prompt_gets_benchmark_audit_playbook_without_static_judge_setup():
    prompt = _stage_h_prompt({}, {})

    assert "Generator Playbook" in prompt
    assert "Cross-representation reconstruction (observed in 4/15 tasks)" in prompt
    assert "Audit every solver-visible source for solution disclosure" in prompt


def test_stage_h_code_exec_uses_bounded_sandbox(tmp_path):
    class Sandbox:
        def __init__(self):
            self.call = None

        def execute(self, command, timeout=None):
            self.call = (command, timeout)
            return {"returncode": 0, "stdout": "ok", "stderr": "", "timed_out": False}

    sandbox = Sandbox()
    tools = _PackageTools(tmp_path, {}, lambda _message: None, None, sandbox)

    result = tools.call("code_exec", {"cmd": "python -V"})

    assert result["stdout"] == "ok"
    assert sandbox.call == ("python -V", None)


def test_verify_package_report_is_exposed_in_agent_workspace(tmp_path, monkeypatch):
    output_dir = tmp_path / "stage-h"
    package_root = output_dir / "task-package"
    package_root.mkdir(parents=True)
    spec_path = tmp_path / "spec.json"
    approval_path = tmp_path / "approval.json"
    spec_path.write_text(json.dumps({
        "task_id": "sample-task",
        "title": "Sample task",
        "category": "software-engineering",
        "subcategory": "testing",
        "environment_plan": {
            "authoring": {"dependencies": {"python": [], "os": []}},
            "solver": {"dependencies": {"python": [], "os": []}},
        },
    }))
    approval_path.write_text(json.dumps({"status": "approved"}))

    def fake_verification(_stage_h_output, report_dir):
        report_dir.mkdir(parents=True)
        report = {
            "status": "failed",
            "automated_status": "failed",
            "summary": "A check failed.",
            "checks": [{"name": "reference", "passed": False}],
        }
        report_path = report_dir / "report.json"
        report_path.write_text(json.dumps(report))
        (report_dir / "report.md").write_text("# Verification\n")
        return report_path

    monkeypatch.setattr(
        "stages.stage_h.package_verification.run_package_verification",
        fake_verification,
    )
    verifier = _make_runtime_verifier(output_dir, spec_path, approval_path)
    result = verifier(package_root, {})

    assert result["failed_cases"] == ["reference"]
    assert result["report_path"] == (
        "/workspace/.taskforge-verification/agent-run-1/report.json"
    )
    assert result["markdown_report_path"].endswith("/report.md")
    assert "checks" not in result  # Full diagnostics stay in the mounted file.

    reports_root = output_dir / "verification"
    sandbox = _make_authoring_sandbox(package_root, tmp_path / "sandbox", reports_root)
    assert sandbox.read_only_mounts == [
        (reports_root.resolve(), "/workspace/.taskforge-verification")
    ]
    assert (reports_root / "agent-run-1" / "report.json").is_file()
