"""Fixed GLM-5.3-Flash endpoint configuration for the agent SDK transport."""
from __future__ import annotations

import os
from infra.glm_pricing import GLM_MODEL_ID

GLM_API_BASE_URL = "https://api.z.ai/api/anthropic"
GLM_CLAUDE_CODE_MODEL = GLM_MODEL_ID


def glm_upstream_config() -> tuple[str, str]:
    """Return the fixed Z.ai GLM endpoint and its API key."""
    api_key = os.environ.get("GLM_API_KEY") or os.environ.get("ZAI_API_KEY")
    if not api_key:
        raise RuntimeError("set GLM_API_KEY or ZAI_API_KEY in .env or the environment")
    return GLM_API_BASE_URL, api_key


def glm_claude_code_env(*, proxy_url: str, max_output_tokens: int,
                        reasoning_effort: str | None = None) -> dict[str, str]:
    """Configure Claude Code to use the local metering proxy."""
    if not proxy_url:
        raise RuntimeError("GLM Claude Code requires the TaskForge accounting proxy")
    model = GLM_CLAUDE_CODE_MODEL
    environment = {
        "ANTHROPIC_AUTH_TOKEN": "taskforge-local-accounting-proxy",
        "ANTHROPIC_BASE_URL": proxy_url,
        "ANTHROPIC_MODEL": model,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(max_output_tokens),
    }
    if reasoning_effort is not None:
        if reasoning_effort not in {"low", "medium", "high", "max"}:
            raise ValueError(f"unsupported GLM reasoning effort: {reasoning_effort}")
        environment["CLAUDE_CODE_EFFORT_LEVEL"] = reasoning_effort
    return environment
