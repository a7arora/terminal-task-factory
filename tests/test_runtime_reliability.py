from types import SimpleNamespace
from threading import Barrier

import pytest

from infra.setup_diagnostics import classify_runtime_error, InfrastructureError
from stages.stage_h import package_verification as verification
from stages.stage_i.refinement_loop import _run_round_trials
from workflows import sequence_runner
from workflows.batch_policy import infrastructure_failure_kind


def test_runtime_classification_preserves_diagnostics():
    stderr = "read-only file system"
    result = classify_runtime_error(125, stderr)
    assert result == {"is_infra_error": True, "category": "docker_storage",
                      "returncode": 125, "stderr": stderr}
    assert not classify_runtime_error(1, "AssertionError: wrong answer")["is_infra_error"]


def test_stage_h_build_preserves_infrastructure_error(tmp_path, monkeypatch):
    monkeypatch.setattr(verification, "_run_task_command", lambda *a, **kw: {
        "returncode": 125, "stderr": "read-only file system"})
    with pytest.raises(InfrastructureError) as caught:
        verification._grade_stage_i_candidate(
            tmp_path, tmp_path, {"build_command": ["build"]}, tmp_path,
            submission_mode="finish", submitted_files=[], run_build=True)
    assert caught.value.diagnostic["stderr"] == "read-only file system"
    assert infrastructure_failure_kind(caught.value) == "runtime_infrastructure"


def test_stage_i_runs_trials_concurrently_and_preserves_grader_errors():
    started = Barrier(3, timeout=5)

    def trial(index):
        started.wait()
        result = {"trial_index": index}
        if index == 1:
            result["grader_infra_error"] = {"returncode": 125}
        return result

    records = _run_round_trials(trial, 3)
    assert list(records) == [1, 2, 3]
    assert records[1]["grader_infra_error"]["returncode"] == 125


def test_preflight_rejects_low_disk_before_docker(monkeypatch):
    monkeypatch.setenv("TASKFORGE_MIN_FREE_GIB", "20")
    monkeypatch.setattr(sequence_runner.shutil, "disk_usage", lambda _: SimpleNamespace(free=1024))
    monkeypatch.setattr(sequence_runner.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected docker call"))
    with pytest.raises(InfrastructureError, match="GiB required") as caught:
        sequence_runner.runtime_preflight()
    assert caught.value.diagnostic["category"] == "host_disk_space"
