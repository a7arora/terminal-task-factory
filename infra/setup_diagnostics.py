"""Recognize common package setup failures in captured command output."""
import re
from typing import Any


def package_setup_diagnostic(result: dict[str, Any]) -> str | None:
    """Return the original diagnostic for recognizable package setup errors."""
    if result.get("returncode") == 0:
        return None
    output = "\n".join(str(result.get(key) or "") for key in ("stderr", "stdout"))
    patterns = (
        r"ModuleNotFoundError:.*",
        r"(?:No module named pip|No matching distribution found for|"
        r"Could not find a version that satisfies|Failed to fetch|"
        r"Unable to locate package|Could not resolve host|"
        r"curl: \(\d+\)|ERROR: Could not install packages).*",
    )
    for pattern in patterns:
        match = re.search(pattern, output, re.IGNORECASE)
        if match:
            line_start = output.rfind("\n", 0, match.start()) + 1
            line_end = output.find("\n", match.end())
            line = output[line_start:line_end if line_end >= 0 else None].strip()
            return f"Possible setup/environment error: {line}"
    return None


def classify_runtime_error(returncode: int | None, stderr: str) -> dict[str, Any]:
    """Classify runtime failures while retaining the original process diagnostics."""
    text = stderr.casefold()
    category = None
    if returncode != 0:
        if any(token in text for token in (
            "cannot connect to the docker daemon", "docker daemon is not running",
            "error during connect", "docker: error response from daemon",
        )):
            category = "docker_daemon"
        elif returncode == 125 and any(token in text for token in (
            "read-only file system", "io.containerd", "no space left on device",
            "input/output error",
        )):
            category = "docker_storage"
        elif "no space left on device" in text or "input/output error" in text:
            category = "host_storage"
    return {"is_infra_error": category is not None, "category": category,
            "returncode": returncode, "stderr": stderr}


class InfrastructureError(RuntimeError):
    """A shared runtime failure that invalidates candidate results."""

    def __init__(self, diagnostic: dict[str, Any]):
        self.diagnostic = diagnostic
        super().__init__(f"infrastructure_error ({diagnostic.get('category')}): "
                         f"{diagnostic.get('stderr') or 'runtime unavailable'}")


def raise_for_runtime_error(result: dict[str, Any]) -> None:
    diagnostic = classify_runtime_error(result.get("returncode"), result.get("stderr") or "")
    if diagnostic["is_infra_error"]:
        raise InfrastructureError(diagnostic)
