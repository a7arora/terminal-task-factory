"""Convenience calls for callers that do not need to retain a conversation."""
from __future__ import annotations

from typing import Any

from .spec import AgentSpec
from .claude.conversation import ClaudeConversation


async def agent_turn(spec: AgentSpec, prompt: str) -> list[Any]:
    """Open a backend conversation, send one prompt, then close it."""
    async with ClaudeConversation(spec) as conversation:
        await conversation.send(prompt)
        return [observation async for observation in conversation.receive()]


async def conversation_turn(conversation: Any, prompt: str) -> list[Any]:
    """Send one prompt over a caller-owned conversation."""
    await conversation.send(prompt)
    return [observation async for observation in conversation.receive()]
