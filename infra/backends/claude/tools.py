"""Small SDK tool helpers, kept out of product orchestration modules."""
from __future__ import annotations

from typing import Any


def ensure_sdk_available() -> None:
    try:
        import claude_agent_sdk  # noqa: F401
    except ImportError as exc:
        raise RuntimeError("Claude Agent SDK is required; install the stage-h or stage-i extra") from exc


def sdk_tool(*args: Any, **kwargs: Any) -> Any:
    try:
        from claude_agent_sdk import tool
    except ImportError as exc:
        raise RuntimeError("Claude Agent SDK is required for this backend") from exc
    return tool(*args, **kwargs)


def create_mcp_server(**kwargs: Any) -> Any:
    try:
        from claude_agent_sdk import create_sdk_mcp_server
    except ImportError as exc:
        raise RuntimeError("Claude Agent SDK is required for this backend") from exc
    return create_sdk_mcp_server(**kwargs)
