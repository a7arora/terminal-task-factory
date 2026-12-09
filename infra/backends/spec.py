"""Product-level launch settings for one agent session.

TaskForge roles describe what an agent should do. Backends translate this value
into provider-specific launch options and observations.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class AgentSpec:
    role_instructions: str
    model: str
    allowed_tools: tuple[str, ...] = ()
    working_directory: Path | str | None = None
    environment: dict[str, str] = field(default_factory=dict)
    mcp_servers: dict[str, Any] = field(default_factory=dict)
    output_schema: dict[str, Any] | None = None
    hooks: dict[str, Any] = field(default_factory=dict)
    plugins: tuple[Any, ...] = ()
    confinement: dict[str, Any] = field(default_factory=dict)
    permission_mode: str = "dontAsk"
    setting_sources: tuple[str, ...] = ()
    strict_mcp_config: bool = True
    max_turns: int | None = None
    max_budget_usd: float | None = None
    extra_options: dict[str, Any] = field(default_factory=dict)
