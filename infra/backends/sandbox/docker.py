"""Docker-backed, network-isolated workspace confinement."""
from __future__ import annotations

import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any

MAX_OUTPUT_CHARS = 60_000
COMMAND_LIMIT_SECONDS = 10 * 60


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
        inspect = _run(["docker", "image", "inspect", self.image_tag], 30)
        load_result = None
        if inspect["returncode"] != 0:
            if self.image_archive is None:
                pulled = _run(["docker", "pull", self.image_tag], 1800)
                if pulled["returncode"] != 0:
                    raise RuntimeError(f"could not pull sandbox image {self.image_tag!r}: {pulled['stderr'][-2000:]}")
                inspect = _run(["docker", "image", "inspect", self.image_tag], 30)
                if inspect["returncode"] != 0:
                    raise RuntimeError(f"pulled sandbox image is not available locally: {self.image_tag!r}")
            elif not self.image_archive.is_file():
                raise FileNotFoundError(f"sandbox runtime image archive is missing: {self.image_archive}")
            else:
                load_result = _run(["docker", "image", "load", "--input", str(self.image_archive.resolve())], 1800)
                if load_result["returncode"] != 0:
                    raise RuntimeError(f"could not load sandbox image: {load_result['stderr'][-2000:]}")
                inspect = _run(["docker", "image", "inspect", self.image_tag], 30)
                if inspect["returncode"] != 0:
                    raise RuntimeError(f"loaded image does not contain expected tag {self.image_tag!r}")

        for path in [self.workspace, *self.workspace.rglob("*")]:
            if path.is_symlink():
                raise ValueError(f"sandbox workspace must not contain symlinks: {path}")
            if path.is_dir():
                path.chmod(0o777)
            elif path.is_file():
                path.chmod(path.stat().st_mode | 0o666)

        command = [
            "docker", "run", "--detach", "--rm", "--name", self.container_name,
            "--network", "none", "--read-only", "--memory", f"{self.memory_mb}m",
            "--cpus", str(self.cpus), "--pids-limit", str(self.pids_limit),
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--env", "HOME=/tmp", "--env", "TMPDIR=/tmp", "--env", "PYTHONDONTWRITEBYTECODE=1",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=512m",
            "--mount", f"type=bind,source={self.workspace},target=/workspace",
            "--workdir", "/workspace", "--user", "1000:1000",
            "--entrypoint", "/bin/sh", self.image_tag,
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
                "capabilities": "dropped", "no_new_privileges": True,
                "read_only_mounts": [(str(source), target) for source, target in self.read_only_mounts]}

    def execute(self, command_text: str, timeout: int) -> dict[str, Any]:
        if not isinstance(command_text, str) or not command_text.strip():
            return {"returncode": 2, "stdout": "", "stderr": "cmd must be a non-empty string", "timed_out": False}
        limit = min(COMMAND_LIMIT_SECONDS, max(1, timeout))
        runner = (
            "import os,signal,subprocess,sys; "
            "p=subprocess.Popen(['/bin/sh','-lc',sys.argv[2]],start_new_session=True); "
            "\ntry: p.wait(timeout=int(sys.argv[1]))\n"
            "except subprocess.TimeoutExpired:\n"
            " os.killpg(p.pid,signal.SIGTERM)\n"
            " try: p.wait(timeout=3)\n"
            " except subprocess.TimeoutExpired: os.killpg(p.pid,signal.SIGKILL); p.wait()\n"
            " sys.stderr.write('command timed out and its process group was terminated\\n'); sys.exit(124)\n"
            "sys.exit(p.returncode)"
        )
        return _run(["docker", "exec", "--workdir", "/workspace", self.container_name,
                     "python", "-c", runner, str(limit), command_text], limit + 10)

    def stop(self) -> dict[str, Any]:
        if self.session_info is None:
            return {"returncode": 0, "stdout": "", "stderr": "sandbox was not started", "timed_out": False}
        if self.session_stop is None:
            self.session_stop = _run(["docker", "stop", "--time", "3", self.container_name], 15)
        return self.session_stop
