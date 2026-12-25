import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from infra.backends.sandbox import docker
from infra.backends.sandbox import command_runner


def response(code=0, stdout="", stderr="", timed_out=False):
    return dict(returncode=code, stdout=stdout, stderr=stderr, timed_out=timed_out)


def sandbox(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return docker.DockerSandbox("example:latest", None, workspace, tmp_path / "logs", {})


def test_default_flags_and_host_bind_survive_restart(tmp_path, monkeypatch):
    box = sandbox(tmp_path)
    (box.workspace / "edit").write_text("persisted")
    calls = []

    def run(argv, timeout):
        calls.append(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            return response(stdout=json.dumps([{"Id": "sha256:example"}]))
        return response()

    monkeypatch.setattr(docker, "_run", run)
    monkeypatch.setattr(docker.shutil, "which", lambda _: "/usr/bin/docker")
    box.start()
    first = calls[-1]
    for flag in ("--init", "--network=none", "--memory=4096m", "--memory-swap=4096m",
                 "nofile=1024:2048", "core=0", "/tmp:rw,exec,nosuid,nodev,size=512m"):
        assert flag in first
    assert first[first.index("--cpus") + 1] == "2"
    assert first[first.index("--pids-limit") + 1] == "256"
    box._recover(response(137))
    second = calls[-1]
    assert first == second
    assert f"type=bind,source={box.workspace},target=/workspace" in second
    assert (box.workspace / "edit").read_text() == "persisted"
    assert "sha256:example" in second


@pytest.mark.parametrize("result", [response(1, stderr="OCI runtime exec failed"),
                                    response(1, stderr="procReady not received"),
                                    response(137), response(None, timed_out=True)])
def test_transport_detection(result):
    assert docker.DockerSandbox._transport_error(result)
    assert not docker.DockerSandbox._transport_error(response(1, stderr="test failed"))


def test_diagnostics_and_restart_cap(tmp_path, monkeypatch):
    box = sandbox(tmp_path)
    calls = []

    def run(argv, timeout):
        calls.append(argv)
        if argv[1] == "inspect":
            return response(stdout='{"OOMKilled":true,"ExitCode":137,"Error":"oom","Running":false}')
        if argv[1] == "stats":
            return response(stdout='{"MemUsage":"4GiB"}')
        if argv[1] == "exec":
            return response(1, stderr="OCI runtime exec failed")
        return response()

    monkeypatch.setattr(docker, "_run", run)
    monkeypatch.setattr(box, "start", lambda: {})
    for _ in range(2):
        result = box.execute("test")
        assert result["container_restarted"]
        assert result["diagnostics"]["oom_killed"] is True
    result = box.execute("test")
    assert result["environment_blocker"]["restarts"] == 2
    assert box.execute("test")["environment_blocker"] == result["environment_blocker"]
    records = [json.loads(line) for line in (box.report_dir / "docker-diagnostics.jsonl").read_text().splitlines()]
    assert len(records) == 3 and records[0]["exit_code"] == 137
    assert [a[1] for a in calls].count("rm") == 3
    assert [a[1] for a in calls][:4] == ["exec", "inspect", "stats", "rm"]


def test_health_check_failure_recovers_without_replay(tmp_path, monkeypatch):
    box = sandbox(tmp_path)
    calls = []

    def run(argv, timeout):
        calls.append(argv)
        if argv[-1] == "true":
            return response(1, stderr="container is not running")
        return response()

    monkeypatch.setattr(docker, "_run", run)
    monkeypatch.setattr(box, "start", lambda: {})
    assert box.execute("baseline test")["container_restarted"]
    assert len([a for a in calls if a[1] == "exec"]) == 2


def test_process_group_cleanup_on_timeout(monkeypatch):
    signals = []

    class Process:
        pid = 123

        def wait(self, timeout=None):
            if timeout:
                raise subprocess.TimeoutExpired("test", timeout)
            return 124

        def poll(self):
            return 124

    monkeypatch.setattr(command_runner.subprocess, "Popen", lambda *a, **kw: Process())
    monkeypatch.setattr(command_runner, "cleanup_group", signals.append)
    monkeypatch.setattr(sys, "argv", ["runner", "1", "0", "sleep 5"])
    assert command_runner.main() == 124
    assert signals == [123]


def test_cleanup_sends_term_then_kill(monkeypatch):
    signals = []
    ticks = iter([0, 0, 2])
    monkeypatch.setattr(command_runner.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    monkeypatch.setattr(command_runner.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(command_runner.time, "sleep", lambda _: None)
    command_runner.cleanup_group(123)
    assert signals[0] == (123, signal.SIGTERM)
    assert signals[-1] == (123, signal.SIGKILL)


@pytest.mark.parametrize("persistent", [False, True])
def test_foreground_completion_cleanup_opt_in(monkeypatch, persistent):
    cleaned = []

    class Process:
        pid = 42

        def wait(self, timeout):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(command_runner.subprocess, "Popen", lambda *a, **kw: Process())
    monkeypatch.setattr(command_runner, "cleanup_group", cleaned.append)
    monkeypatch.setattr(sys, "argv", ["runner", "10", str(int(persistent)), "test"])
    assert command_runner.main() == 0
    assert cleaned == ([] if persistent else [42])
