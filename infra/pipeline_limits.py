"""Read stage agent and model response limits from the checked-in YAML files."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import sys
from typing import Any

import yaml

_CONFIG_DIRS = (Path(__file__).resolve().parents[1] / "config", Path(sys.prefix) / "config")


@lru_cache(maxsize=2)
def _load_config(filename: str) -> dict[str, Any]:
    path = next((directory / filename for directory in _CONFIG_DIRS if (directory / filename).is_file()), None)
    if path is None:
        raise FileNotFoundError(f"Pipeline limits config {filename} not found in {_CONFIG_DIRS}")
    with path.open(encoding="utf-8") as stream:
        value = yaml.safe_load(stream)
    if not isinstance(value, dict) or not isinstance(value.get("stages"), dict):
        raise ValueError(f"Invalid pipeline limits config: {path}")
    return value


def agent_limits(stage: str, role: str) -> dict[str, Any]:
    """Return a copy of the configured limits for one stage and agent role."""
    stages = _load_config("stage_agentlimits.yaml")["stages"]
    try:
        limits = stages[stage][role]
    except KeyError as exc:
        raise KeyError(f"No agent limits configured for stage {stage}, role {role}") from exc
    if not isinstance(limits, dict):
        raise ValueError(f"Agent limits for stage {stage}, role {role} must be a mapping")
    return dict(limits)


def model_token_limit(stage: str, role: str) -> int:
    """Return the configured maximum output tokens for a stage/role."""
    stages = _load_config("stage_modeltokenlimits.yaml")["stages"]
    try:
        value = stages[stage][role]
    except KeyError as exc:
        raise KeyError(f"No model token limit configured for stage {stage}, role {role}") from exc
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"Token limit for stage {stage}, role {role} must be a positive integer")
    return value


def warning_threshold_fraction() -> float:
    value = _load_config("stage_agentlimits.yaml").get("warning_threshold_fraction")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < 1:
        raise ValueError("warning_threshold_fraction must be greater than 0 and less than 1")
    return float(value)
