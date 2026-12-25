from pathlib import Path

import pytest

from workflows.submission import resolve_finish_files
from stages.stage_h import package_verification


def test_finish_paths_are_mapped_from_container_to_host(tmp_path):
    workspace = tmp_path / "trial"
    deliverable = workspace / "deliverable" / "reports"
    deliverable.mkdir(parents=True)
    submitted = deliverable / "summary.txt"
    submitted.write_text("complete", encoding="utf-8")

    assert resolve_finish_files(
        workspace,
        ["/workspace/deliverable/reports/summary.txt"],
    ) == [submitted.resolve()]


@pytest.mark.parametrize("path", [
    "/tmp/deliverable/summary.txt",
    "/workspace/deliverable/../summary.txt",
    "deliverable/summary.txt",
    "/workspace/deliverable/missing.txt",
])
def test_finish_rejects_paths_outside_the_existing_deliverable(tmp_path, path):
    deliverable = tmp_path / "trial" / "deliverable"
    deliverable.mkdir(parents=True)

    with pytest.raises(ValueError):
        resolve_finish_files(tmp_path / "trial", [path])


def test_finish_rejects_symlinked_deliverables(tmp_path):
    workspace = tmp_path / "trial"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("private", encoding="utf-8")
    deliverable = workspace / "deliverable"
    deliverable.mkdir()
    (deliverable / "result.txt").symlink_to(outside)

    with pytest.raises(ValueError, match="symlink"):
        resolve_finish_files(workspace, ["/workspace/deliverable/result.txt"])


def test_finish_rejects_empty_file_list(tmp_path):
    with pytest.raises(ValueError, match="at least one file"):
        resolve_finish_files(tmp_path, [])


def test_package_reference_uses_finish_submission_and_deliverable_staging(tmp_path, monkeypatch):
    package_dir = tmp_path / "stage-h" / "task-package"
    (package_dir / "workspace").mkdir(parents=True)
    (package_dir / "workspace" / "README.md").write_text("starter", encoding="utf-8")
    reference_dir = package_dir / "solutions" / "reference"
    reference_dir.mkdir(parents=True)
    (reference_dir / "eval.py").write_text("# reference evaluator", encoding="utf-8")
    temp_root = tmp_path / "runs"
    temp_root.mkdir()

    def fake_run_task(_package_dir, workspace, _config, _command, label, **_kwargs):
        if label.startswith("solution:"):
            (workspace / "answer.txt").write_text("reference answer", encoding="utf-8")
        return {"label": label, "returncode": 0}

    submissions = []

    def fake_grade(stage_h_output, workspace, files, output_dir, *, docker_image):
        submissions.append((stage_h_output, workspace, files, docker_image))
        assert (workspace / "deliverable" / "answer.txt").read_text() == "reference answer"
        submitted = {Path(path).relative_to(workspace / "deliverable").as_posix(): Path(path).read_text()
                     for path in files}
        assert submitted == {"answer.txt": "reference answer", "eval.py": "# reference evaluator"}
        return {"passed": True, "grader_result": {"passed": True}}

    monkeypatch.setattr(package_verification, "_run_task_command", fake_run_task)
    monkeypatch.setattr(package_verification, "grade_stage_i_submission", fake_grade)
    config = {
        "build_command": "",
        "docker_image": "taskforge:test",
        "reference_solution_command": "python /reference/solve.py",
        "grader_command": "python /grader/grade.py",
    }

    result = package_verification._run_case(
        package_dir,
        package_dir / "workspace",
        temp_root,
        config,
        {"name": "reference", "command": config["reference_solution_command"],
         "expected_pass": True, "reference": True},
    )

    assert result["passed"]
    assert result["grader_passed_reference"]
    assert len(submissions) == 1
    assert submissions[0][0] == package_dir.parent


def test_submission_grading_normalizes_macos_temp_path_aliases(tmp_path, monkeypatch):
    real_workspace = tmp_path / "private" / "workspace"
    (real_workspace / "deliverable").mkdir(parents=True)
    submitted = real_workspace / "deliverable" / "eval.py"
    submitted.write_text("print('ok')", encoding="utf-8")
    alias_workspace = tmp_path / "var" / "workspace"
    alias_workspace.parent.mkdir()
    alias_workspace.symlink_to(real_workspace, target_is_directory=True)
    output_dir = tmp_path / "grader"

    monkeypatch.setattr(package_verification, "_load_manifest", lambda _package: {"build_command": ""})
    monkeypatch.setattr(package_verification, "_copy_workspace", lambda _source, target: target.mkdir())
    graded = {}

    def fake_grade(_package, _workspace, _config, _output, *, submission_mode,
                   submitted_files, run_build, build_result=None):
        graded["files"] = submitted_files
        return {"passed": True}

    monkeypatch.setattr(package_verification, "_grade_stage_i_candidate", fake_grade)

    result = package_verification.grade_stage_i_submission(
        tmp_path / "stage-h",
        alias_workspace,
        [str(submitted)],
        output_dir,
        docker_image="taskforge:test",
    )

    assert result["passed"]
    assert graded["files"][0]["deliverable_path"] == "deliverable/eval.py"
