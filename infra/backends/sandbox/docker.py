"""Docker-backed, network-isolated workspace confinement."""
from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any

from .runtime import runtime_flags

MAX_OUTPUT_CHARS = 60_000
DEFAULT_COMMAND_TIMEOUT = 120
MAX_RESTARTS = 2
RUNNER_SOURCE = Path(__file__).with_name("command_runner.py").read_text(encoding="utf-8")


def _run(command: list[str], timeout: int) -> dict[str, Any]:
    try:
        result = subprocess.run(command, text=True, capture_output=True, timeout=timeout, check=False)
        return {"returncode": result.returncode, "stdout": result.stdout[-MAX_OUTPUT_CHARS:],
                "stderr": result.stderr[-MAX_OUTPUT_CHARS:], "timed_out": False}
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = exc.stderr if isinstance(exc.stderr, str) else ""
        return {"returncode": None, "stdout": stdout[-MAX_OUTPUT_CHARS:],
                "stderr": stderr[-MAX_OUTPUT_CHARS:], "timed_out": True}


class DockerSandbox:
    """Own a Docker container that confines agent shell commands to a workspace."""

    def __init__(self, image_tag: str, image_archive: Path | None, workspace: Path, report_dir: Path,
                 limits: dict[str, Any], *, read_only_mounts: list[tuple[Path, str]] | None = None):
        self.image_tag = image_tag
        self.image_archive = image_archive
        self.workspace = workspace.resolve()
        self.report_dir = report_dir
        self.memory_mb = int(limits.get("memory_mb", 4096))
        self.cpus = limits.get("cpus", 2)
        self.pids_limit = int(limits.get("pids_limit", 256))
        self.command_timeout = max(1, int(limits.get("command_timeout_seconds", DEFAULT_COMMAND_TIMEOUT)))
        self.tmp_mb = int(limits.get("tmp_mb", 512))
        self.restart_count = 0
        self.blocker: dict[str, Any] | None = None
        self.runtime_image = image_tag
        self.read_only_mounts = [(source.resolve(), target) for source, target in (read_only_mounts or [])]
        self.container_name = f"taskforge-agent-{uuid.uuid4().hex[:12]}"
        self.session_info: dict[str, Any] | None = None
        self.session_stop: dict[str, Any] | None = None

    def __enter__(self) -> "DockerSandbox":
        self.session_info = self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        if self.session_info is not None and self.session_stop is None:
            self.session_stop = self.stop()
        return False

    def start(self) -> dict[str, Any]:
        if self.session_info is not None:
            return self.session_info
        if shutil.which("docker") is None:
            raise RuntimeError("Agent sandbox requires Docker; no host-shell fallback is provided")
        inspect = _run(["docker", "image", "inspect", self.runtime_image], 30)
        load_result = None
        if inspect["returncode"] != 0:
            if self.image_archive is None:
                pulled = _run(["docker", "pull", self.image_tag], 1800)
                if pulled["returncode"] != 0:
                    raise RuntimeError(f"could not pull sandbox image {self.image_tag!r}: {pulled['stderr'][-2000:]}")
                inspect = _run(["docker", "image", "inspect", self.runtime_image], 30)
                if inspect["returncode"] != 0:
                    raise RuntimeError(f"pulled sandbox image is not available locally: {self.image_tag!r}")
            elif not self.image_archive.is_file():
                raise FileNotFoundError(f"sandbox runtime image archive is missing: {self.image_archive}")
            else:
                load_result = _run(["docker", "image", "load", "--input", str(self.image_archive.resolve())], 1800)
                if load_result["returncode"] != 0:
                    raise RuntimeError(f"could not load sandbox image: {load_result['stderr'][-2000:]}")
                inspect = _run(["docker", "image", "inspect", self.runtime_image], 30)
                if inspect["returncode"] != 0:
                    raise RuntimeError(f"loaded image does not contain expected tag {self.image_tag!r}")

        # Pin the locally resolved image for subsequent restarts.
        try:
            image_info = json.loads(inspect["stdout"])
            if isinstance(image_info, list) and image_info and image_info[0].get("Id"):
                self.runtime_image = image_info[0]["Id"]
        except (ValueError, TypeError, AttributeError):
            pass

        for path in [self.workspace, *self.workspace.rglob("*")]:
            if path.is_symlink():
                raise ValueError(f"sandbox workspace must not contain symlinks: {path}")
            if path.is_dir():
                path.chmod(0o777)
            elif path.is_file():
                path.chmod(path.stat().st_mode | 0o666)

        command = [
            "docker", "run", "--detach", "--name", self.container_name,
            *runtime_flags({"memory_mb": self.memory_mb, "cpus": self.cpus,
                            "pids_limit": self.pids_limit, "tmp_mb": self.tmp_mb}),
            "--read-only",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--env", "HOME=/tmp", "--env", "TMPDIR=/tmp", "--env", "PYTHONDONTWRITEBYTECODE=1",
            "--mount", f"type=bind,source={self.workspace},target=/workspace",
            "--workdir", "/workspace", "--user", "1000:1000",
            "--entrypoint", "/bin/sh", self.runtime_image,
            "-c", "while :; do sleep 3600; done",
        ]
        extra_mount_args: list[str] = []
        for source, target in self.read_only_mounts:
            if not source.exists():
                raise FileNotFoundError(f"read-only sandbox mount source does not exist: {source}")
            extra_mount_args.extend(["--mount", f"type=bind,source={source},target={target},readonly"])
        insert_at = command.index("--workdir")
        command[insert_at:insert_at] = extra_mount_args
        started = _run(command, 60)
        if started["returncode"] != 0:
            raise RuntimeError(f"could not start isolated agent container: {started['stderr'][-4000:]}")
        self.session_info = {"command": command, "start": started, "image_tag": self.image_tag,
                             "image_load": load_result, "confinement": self.policy()}
        return self.session_info

    def policy(self) -> dict[str, Any]:
        return {"network": "none", "filesystem": "read-only root; writable workspace mount",
                "memory_mb": self.memory_mb, "cpus": self.cpus, "pids_limit": self.pids_limit,
                "tmp_mb": self.tmp_mb, "command_timeout_seconds": self.command_timeout,
                "capabilities": "dropped", "no_new_privileges": True,
                "read_only_mounts": [(str(source), target) for source, target in self.read_only_mounts]}

    def _diagnostics(self, result: dict[str, Any]) -> dict[str, Any]:
        inspected = _run(["docker", "inspect", "--format", "{{json .State}}", self.container_name], 15)
        stats = _run(["docker", "stats", "--no-stream", "--format", "{{json .}}", self.container_name], 15)
        try:
            state = json.loads(inspected["stdout"]) if inspected["returncode"] == 0 else {}
            if not isinstance(state, dict):
                state = {}
        except (ValueError, TypeError):
            state = {}
        record = {
            "container": self.container_name,
            "restart_count": self.restart_count,
            "oom_killed": state.get("OOMKilled"),
            "exit_code": state.get("ExitCode"),
            "error": state.get("Error"),
            "running": state.get("Running"),
            "inspect": inspected,
            "stats": stats,
            "command_returncode": result.get("returncode"),
            "command_stderr": result.get("stderr", "")[-2000:],
        }
        self.report_dir.mkdir(parents=True, exist_ok=True)
        with (self.report_dir / "docker-diagnostics.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record) + "\n")
        return record

    @staticmethod
    def _transport_error(result: dict[str, Any]) -> bool:
        message = (result.get("stderr", "") + " " + result.get("stdout", "")).lower()
        return (result.get("returncode") == 137 or result.get("timed_out", False)
                or "oci runtime exec failed" in message or "procready not received" in message)

    def _recover(self, result: dict[str, Any]) -> dict[str, Any]:
        record = self._diagnostics(result)
        summary = {key: record[key] for key in ("oom_killed", "exit_code", "error", "running")}
        if self.restart_count >= MAX_RESTARTS:
            _run(["docker", "rm", "--force", self.container_name], 30)
            self.session_info = None
            self.blocker = {"reason": "Docker restart limit reached",
                            "diagnostics": summary, "restarts": self.restart_count}
            return {**result, "environment_blocker": self.blocker}
        _run(["docker", "rm", "--force", self.container_name], 30)
        self.restart_count += 1
        self.session_info = None
        self.session_stop = None
        try:
            self.start()
        except (RuntimeError, OSError, ValueError) as exc:
            self.blocker = {"reason": str(exc), "diagnostics": summary, "restarts": self.restart_count}
            return {**result, "environment_blocker": self.blocker}
        return {**result, "container_restarted": True, "diagnostics": summary,
                "restarts": self.restart_count,
                "recovery_hint": "Command completion is uncertain. Bound test runtimes and clean up children before retrying."}

    def execute(self, command_text: str, timeout: int | None = None, *,
                persistent_background: bool = False) -> dict[str, Any]:
        if self.blocker is not None:
            return {"returncode": None, "stdout": "", "stderr": "Docker environment blocked",
                    "timed_out": False, "environment_blocker": self.blocker}
        if not isinstance(command_text, str) or not command_text.strip():
            return {"returncode": 2, "stdout": "", "stderr": "cmd must be a non-empty string", "timed_out": False}
        limit = min(self.command_timeout, max(1, timeout if timeout is not None else self.command_timeout))
        result = _run(["docker", "exec", "--workdir", "/workspace", self.container_name,
                       "python", "-c", RUNNER_SOURCE, str(limit), "1" if persistent_background else "0",
                       command_text], limit + 10)
        if self._transport_error(result):
            return self._recover(result)
        # Check transport health immediately, including after baseline test commands.
        health = _run(["docker", "exec", self.container_name, "true"], 15)
        if health.get("returncode") != 0 or self._transport_error(health):
            return self._recover(health)
        return result

    def stop(self) -> dict[str, Any]:
        if self.session_info is None:
            return {"returncode": 0, "stdout": "", "stderr": "sandbox was not started", "timed_out": False}
        if self.session_stop is None:
            self.session_stop = _run(["docker", "stop", "--time", "3", self.container_name], 15)
            self.session_stop["remove"] = _run(["docker", "rm", "--force", self.container_name], 30)
        return self.session_stop
