"""Claude Agent SDK adapter. SDK imports are intentionally isolated here."""

from .conversation import ClaudeConversation, ClaudeObservation
from .provider_config import GLM_CLAUDE_CODE_MODEL, glm_claude_code_env, glm_upstream_config
from .spec_to_options import spec_to_options
from .tools import create_mcp_server, ensure_sdk_available, sdk_tool

__all__ = [
    "ClaudeConversation", "ClaudeObservation", "spec_to_options", "create_mcp_server",
    "ensure_sdk_available", "sdk_tool", "GLM_CLAUDE_CODE_MODEL", "glm_claude_code_env",
    "glm_upstream_config",
]
