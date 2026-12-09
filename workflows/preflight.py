"""Upfront infrastructure checks for full TaskForge campaigns."""
from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any


GITHUB_MCP_IMAGE_CONFIG = "github"
PYTHON_PREFLIGHT_IMAGE = "python:3.12-slim"
PREFLIGHT_PACKAGE = "certifi"
MIN_HOST_FREE_BYTES = 5 * 1024**3
MCP_STARTUP_TIMEOUT_SECONDS = 90


class WorkflowPreflightError(RuntimeError):
    def __init__(self, report: dict[str, Any]):
        self.report = report
        failed = [check for check in report["checks"] if check["status"] == "failed"]
        summary = "; ".join(f"{item['name']}: {item['message']}" for item in failed)
        super().__init__(f"full-workflow preflight failed: {summary}")


def _run(command: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)


def _check(report: dict[str, Any], name: str, command: list[str], timeout: int = 60) -> dict[str, Any]:
    try:
        result = _run(command, timeout)
        status = "passed" if result.returncode == 0 else "failed"
        message = result.stdout.strip() if status == "passed" else (result.stderr or result.stdout).strip()
        check = {
            "name": name,
            "status": status,
            "command": command,
            "returncode": result.returncode,
            "message": message[-3000:],
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        check = {"name": name, "status": "failed", "command": command,
                 "message": f"{type(exc).__name__}: {exc}"}
    report["checks"].append(check)
    return check


def _mcp_image(config_path: Path) -> str:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    github = config.get(GITHUB_MCP_IMAGE_CONFIG)
    if not isinstance(github, dict):
        raise ValueError("MCP config must contain a github server entry")
    args = github.get("args", [])
    if not isinstance(args, list):
        raise ValueError("MCP config github.args must be an array")
    images = [item for item in args if isinstance(item, str) and "/" in item and ("@sha256:" in item or ":" in item.rsplit("/", 1)[-1])]
    if not images:
        raise ValueError("could not find a Docker image reference in the github MCP server args")
    return images[-1]


async def _check_mcp_startup(config_path: Path) -> None:
    from infra.mcp_runtime import MCPRuntime, load_mcp_config

    config = load_mcp_config(str(config_path))
    async with MCPRuntime(config) as runtime:
        missing = {"search_repositories", "get_file_contents", "get_commit"} - set(
            runtime.server_tools.get("github", {})
        )
        if missing:
            raise RuntimeError(f"GitHub MCP is missing required tools: {sorted(missing)}")


def _persist_report(output_dir: Path, report: dict[str, Any]) -> Path:
    path = output_dir / "preflight.json"
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def run_full_workflow_preflight(mcp_config_path: Path | None, output_dir: Path) -> dict[str, Any]:
    """Verify shared Docker, registry, package-index, and MCP prerequisites.

    Task-specific Python images and exact wheel pins are produced later by Stage H,
    so this checks a representative official Python image and a real PyPI download.
    Stage H still verifies its exact image and wheels before Stage I can proceed.
    """
    output_dir = output_dir.expanduser().resolve()
    config_path = mcp_config_path.expanduser().resolve() if mcp_config_path is not None else None
    report: dict[str, Any] = {
        "kind": "full_workflow_preflight",
        "status": "running",
        "started_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "host": {"system": platform.system(), "architecture": platform.machine()},
        "checks": [],
    }

    host_disk_ok = False
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        free_bytes = shutil.disk_usage(output_dir).free
        host_disk_ok = free_bytes >= MIN_HOST_FREE_BYTES
        report["host"]["output_filesystem_free_bytes"] = free_bytes
        report["checks"].append({
            "name": "host_output_disk_space",
            "status": "passed" if host_disk_ok else "failed",
            "minimum_free_bytes": MIN_HOST_FREE_BYTES,
            "free_bytes": free_bytes,
            "message": f"{free_bytes / 1024**3:.1f} GiB free; minimum is {MIN_HOST_FREE_BYTES / 1024**3:.0f} GiB",
        })
    except OSError as exc:
        report["checks"].append({"name": "host_output_disk_space", "status": "failed",
                                 "message": f"cannot inspect/create output directory: {exc}"})

    docker = shutil.which("docker")
    report["docker_cli"] = docker
    if docker is None:
        report["checks"].append({"name": "docker_cli", "status": "failed", "message": "docker executable was not found on PATH"})
    else:
        info = _check(report, "docker_daemon", [docker, "info", "--format", "{{.OSType}}|{{.Architecture}}|{{.DockerRootDir}}"], 30)
        if info["status"] == "passed":
            parts = info["message"].split("|", 2)
            if len(parts) == 3:
                os_type, architecture, docker_root = parts
                report["docker"] = {"os": os_type, "architecture": architecture, "root": docker_root}
                check_status = "passed" if os_type == "linux" and architecture in {"amd64", "arm64", "aarch64"} else "failed"
                report["checks"].append({"name": "docker_platform", "status": check_status,
                                         "message": f"Docker server reports {os_type}/{architecture}"})
            else:
                report["checks"].append({"name": "docker_platform", "status": "failed",
                                         "message": "Docker info returned an unrecognized platform string"})
        _check(report, "docker_storage_report", [docker, "system", "df"], 60)

        docker_architecture = None
        if info["status"] == "passed" and "docker" in report:
            docker_architecture = report["docker"]["architecture"].lower()
            docker_architecture = {"aarch64": "arm64", "x86_64": "amd64"}.get(docker_architecture, docker_architecture)

        if info["status"] == "passed" and config_path is not None and config_path.is_file() and host_disk_ok:
            try:
                mcp_image = _mcp_image(config_path)
                report["github_mcp_image"] = mcp_image
                mcp_pull = _check(report, "pull_github_mcp_image", [docker, "pull", mcp_image], 900)
                if mcp_pull["status"] == "passed":
                    mcp_inspect = _check(report, "inspect_github_mcp_image",
                                         [docker, "image", "inspect", "--format={{.Os}}/{{.Architecture}}", mcp_image], 30)
                    if mcp_inspect["status"] == "passed":
                        image_platform = mcp_inspect["message"].strip().lower()
                        report["github_mcp_image_platform"] = image_platform
                        image_architecture = image_platform.split("/", 1)[-1]
                        if not image_platform.startswith("linux/") or (
                            docker_architecture and image_architecture != docker_architecture
                        ):
                            mcp_inspect["status"] = "failed"
                            mcp_inspect["message"] = (
                                f"Docker server is linux/{docker_architecture}; "
                                f"GitHub MCP image is {image_platform}"
                            )
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                report["checks"].append({"name": "pull_github_mcp_image", "status": "failed", "message": str(exc)})

            python_pull = _check(report, "pull_python_preflight_image", [docker, "pull", PYTHON_PREFLIGHT_IMAGE], 900)
            if python_pull["status"] == "passed":
                docker_disk = _check(report, "docker_vm_disk_space", [
                    docker, "run", "--rm", "--pull=never", "--network=none", PYTHON_PREFLIGHT_IMAGE,
                    "python", "-c", "import shutil; print(shutil.disk_usage('/').free)",
                ], 60)
                if docker_disk["status"] == "passed":
                    try:
                        available_bytes = int(docker_disk["message"].strip().splitlines()[-1])
                    except (ValueError, IndexError):
                        docker_disk["status"] = "failed"
                        docker_disk["message"] = "could not parse Docker container filesystem free-space result"
                    else:
                        report["docker"]["container_filesystem_free_bytes"] = available_bytes
                        docker_disk["free_bytes"] = available_bytes
                        docker_disk["minimum_free_bytes"] = MIN_HOST_FREE_BYTES
                        if available_bytes < MIN_HOST_FREE_BYTES:
                            docker_disk["status"] = "failed"
                        docker_disk["message"] = (
                            f"{available_bytes / 1024**3:.1f} GiB free in Docker; "
                            f"minimum is {MIN_HOST_FREE_BYTES / 1024**3:.0f} GiB"
                        )
                inspect = _check(report, "inspect_python_preflight_image",
                                 [docker, "image", "inspect", "--format={{.Os}}/{{.Architecture}}", PYTHON_PREFLIGHT_IMAGE], 30)
                if inspect["status"] == "passed":
                    platform_value = inspect["message"].strip()
                    report["python_preflight_image_platform"] = platform_value
                    image_architecture = platform_value.lower().split("/", 1)[-1]
                    if not platform_value.startswith("linux/") or (
                        docker_architecture and image_architecture != docker_architecture
                    ):
                        inspect["status"] = "failed"
                        inspect["message"] = (
                            f"Docker server is linux/{docker_architecture}; "
                            f"Python preflight image is {platform_value}"
                        )

                _check(report, "docker_bridge_and_pypi_download", [
                    docker, "run", "--rm", "--pull=never", "--network=bridge", PYTHON_PREFLIGHT_IMAGE,
                    "python", "-m", "pip", "download", "--disable-pip-version-check", "--no-input",
                    "--only-binary=:all:", "--no-deps", "--dest", "/tmp/taskforge-preflight", PREFLIGHT_PACKAGE,
                ], 300)
        elif info["status"] == "passed" and not host_disk_ok:
            report["checks"].append({"name": "docker_image_and_package_checks", "status": "skipped",
                                     "message": "skipped to avoid pulling images because host output disk space is below the minimum"})

    if config_path is None or not config_path.is_file():
        report["checks"].append({"name": "mcp_config", "status": "failed",
                                 "message": f"MCP config does not exist: {config_path or '(not supplied)'}"})
    else:
        if not (os.environ.get("GLM_API_KEY") or os.environ.get("ZAI_API_KEY")):
            report["checks"].append({"name": "glm_credentials", "status": "failed", "message": "set GLM_API_KEY or ZAI_API_KEY"})
        else:
            report["checks"].append({"name": "glm_credentials", "status": "passed", "message": "GLM API key is configured (value omitted)"})
        if not os.environ.get("GITHUB_TOKEN"):
            report["checks"].append({"name": "github_credentials", "status": "failed", "message": "set GITHUB_TOKEN"})
        else:
            report["checks"].append({"name": "github_credentials", "status": "passed", "message": "GitHub token is configured (value omitted)"})
        if config_path is not None and config_path.is_file():
            try:
                asyncio.run(asyncio.wait_for(
                    _check_mcp_startup(config_path), timeout=MCP_STARTUP_TIMEOUT_SECONDS
                ))
                report["checks"].append({"name": "mcp_startup", "status": "passed", "message": "reference and GitHub MCP servers initialized and exposed required tools"})
            except Exception as exc:
                report["checks"].append({"name": "mcp_startup", "status": "failed", "message": f"{type(exc).__name__}: {exc}"})

    failed = [item for item in report["checks"] if item["status"] == "failed"]
    report["status"] = "failed" if failed else "passed"
    report["finished_at_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        report["report_path"] = str(_persist_report(output_dir, report))
    except OSError as exc:
        report["checks"].append({"name": "write_preflight_report", "status": "failed", "message": str(exc)})
        report["status"] = "failed"
    if report["status"] != "passed":
        raise WorkflowPreflightError(report)
    return report
