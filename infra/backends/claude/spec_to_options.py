"""Translate a product AgentSpec into Claude Agent SDK options."""
from __future__ import annotations

from typing import Any

from ..spec import AgentSpec


def spec_to_options(spec: AgentSpec) -> Any:
    try:
        from claude_agent_sdk import ClaudeAgentOptions
    except ImportError as exc:
        raise RuntimeError("install Claude Agent SDK support with: python -m pip install -e '.[stage-h]'") from exc

    options: dict[str, Any] = {
        "model": spec.model,
        "system_prompt": spec.role_instructions,
        "tools": [],
        "mcp_servers": spec.mcp_servers,
        "allowed_tools": list(spec.allowed_tools),
        "permission_mode": spec.permission_mode,
        "setting_sources": list(spec.setting_sources),
        "strict_mcp_config": spec.strict_mcp_config,
        "max_turns": spec.max_turns,
        "max_budget_usd": spec.max_budget_usd,
        "env": dict(spec.environment),
    }
    if spec.working_directory is not None:
        options["cwd"] = str(spec.working_directory)
    if spec.hooks:
        options["hooks"] = spec.hooks
    if spec.plugins:
        options["plugins"] = list(spec.plugins)
    if spec.output_schema is not None:
        options["output_format"] = {"type": "json_schema", "schema": spec.output_schema}
    options.update(spec.extra_options)
    return ClaudeAgentOptions(**options)
