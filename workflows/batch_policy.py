"""Failure classification for deciding whether a candidate batch should continue."""
from __future__ import annotations

from typing import Any


class BatchExecutionError(RuntimeError):
    """Raised after a batch finishes with one or more failed candidates."""

    def __init__(self, failures: list[dict[str, Any]], *, stopped_early: bool):
        self.failures = failures
        self.stopped_early = stopped_early
        super().__init__(
            (f"candidate batch aborted after infrastructure failure" if stopped_early and any(
                failure.get("infrastructure_kind") == "runtime_infrastructure" for failure in failures
            ) else f"candidate batch failed: {len(failures)} candidate(s) failed")
            + ("; stopped early after a shared infrastructure failure" if stopped_early else "")
        )


def _exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def infrastructure_failure_kind(exc: BaseException) -> str | None:
    """Return a stable shared-service category, or None for candidate failures."""
    from infra.setup_diagnostics import InfrastructureError
    if any(isinstance(item, InfrastructureError) for item in _exception_chain(exc)):
        return "runtime_infrastructure"
    parts: list[str] = []
    for item in _exception_chain(exc):
        parts.extend((type(item).__name__.lower(), str(item).lower()))
        status = getattr(item, "status_code", None) or getattr(item, "code", None)
        body = getattr(item, "body", None)
        if body is None:
            body = getattr(item, "_taskforge_body", None)
        if isinstance(body, dict):
            error = body.get("error")
            code = error.get("code") if isinstance(error, dict) else body.get("code")
            if code is not None:
                parts.append(f"provider_code_{code}")
        elif isinstance(body, (str, bytes)):
            rendered_body = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
            parts.append(rendered_body.lower())
        if status in (401, 403):
            parts.append("provider_auth_status")
    text = " ".join(parts)
    if any(token in text for token in (
        "insufficient balance", "no resource package", "provider_code_1113",
        "invalid api key", "incorrect api key", "unauthorized", "authenticationerror",
        "provider_auth_status", "quota exceeded", "billing issue",
    )):
        return "provider_auth_or_billing"
    if any(token in text for token in (
        "cannot connect to the docker daemon", "docker daemon is not running",
        "docker.errors", "could not start isolated agent container", "no space left on device",
        "image pull", "pull access denied", "manifest unknown", "docker client",
        "invalid mount config for type \"bind\"", "bind source path does not exist",
        "docker: error response from daemon", "docker: error during connect",
    )):
        return "docker_infrastructure"
    if any(token in text for token in (
        "mcpruntime", "mcp server", "mcp support", "stdio_client", "client session",
        "failed to initialize", "server process exited", "failed to start mcp",
    )):
        return "mcp_infrastructure"
    if any(token in text for token in (
        "apiconnectionerror", "connecterror", "readtimeout", "connecttimeout",
        "network is unreachable", "temporary failure in name resolution",
        "connection reset", "connection refused", "timed out", "http 5",
    )):
        return "provider_transport"
    if "provider_code_1302" in text or "provider_code_1305" in text or "http 429" in text:
        return "provider_rate_limit"
    return None
