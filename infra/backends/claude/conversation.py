"""Live Claude SDK transport and semantic message adaptation."""
from __future__ import annotations

from dataclasses import dataclass, field
import sys
from typing import Any, AsyncIterator

from ..spec import AgentSpec
from .spec_to_options import spec_to_options


@dataclass(frozen=True)
class ClaudeObservation:
    """Provider-neutral view of a message from an agent session."""

    kind: str
    blocks: tuple[dict[str, Any], ...] = ()
    data: dict[str, Any] = field(default_factory=dict)


class ClaudeConversation:
    """Own an SDK client and expose semantic observations to the engine."""

    def __init__(self, spec: AgentSpec):
        self.spec = spec
        self._client: Any = None
        self._message_types: tuple[type, type, type, type, type, type] | None = None
        self._sandbox: Any = spec.confinement.get("sandbox") if spec.confinement else None

    async def __aenter__(self) -> "ClaudeConversation":
        try:
            from claude_agent_sdk import (
                AssistantMessage, ClaudeSDKClient, ResultMessage, TextBlock, ThinkingBlock,
                ToolResultBlock, ToolUseBlock, UserMessage,
            )
        except ImportError as exc:
            raise RuntimeError("install Claude Agent SDK support with: python -m pip install -e '.[stage-h]'") from exc
        self._message_types = (
            AssistantMessage, ResultMessage, TextBlock, ToolUseBlock,
            UserMessage, ToolResultBlock, ThinkingBlock,
        )
        if self._sandbox is not None:
            self._sandbox.__enter__()
        try:
            self._client = ClaudeSDKClient(options=spec_to_options(self.spec))
            await self._client.__aenter__()
        except BaseException:
            if self._sandbox is not None:
                self._sandbox.__exit__(*sys.exc_info())
            raise
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> Any:
        try:
            if self._client is not None:
                await self._client.__aexit__(exc_type, exc, traceback)
        finally:
            if self._sandbox is not None:
                self._sandbox.__exit__(exc_type, exc, traceback)
        return False

    async def send(self, prompt: str) -> None:
        if self._client is None:
            raise RuntimeError("conversation is not open")
        await self._client.query(prompt)

    async def receive(self) -> AsyncIterator[ClaudeObservation]:
        if self._client is None or self._message_types is None:
            raise RuntimeError("conversation is not open")
        (AssistantMessage, ResultMessage, TextBlock, ToolUseBlock,
         UserMessage, ToolResultBlock, ThinkingBlock) = self._message_types
        async for message in self._client.receive_response():
            if isinstance(message, AssistantMessage):
                blocks: list[dict[str, Any]] = []
                for block in message.content:
                    if isinstance(block, ToolUseBlock):
                        blocks.append({"type": "tool_use", "id": block.id, "name": block.name, "input": block.input})
                    elif isinstance(block, TextBlock):
                        blocks.append({"type": "text", "text": block.text})
                    elif isinstance(block, ThinkingBlock):
                        blocks.append({
                            "type": "thinking", "thinking": block.thinking,
                        })
                yield ClaudeObservation("assistant", tuple(blocks), {
                    "usage": getattr(message, "usage", None),
                    "stop_reason": getattr(message, "stop_reason", None),
                })
            elif isinstance(message, UserMessage):
                blocks = []
                content = message.content if isinstance(message.content, list) else []
                for block in content:
                    if isinstance(block, ToolResultBlock):
                        blocks.append({"type": "tool_result", "tool_use_id": block.tool_use_id,
                                       "content": block.content, "is_error": bool(block.is_error)})
                yield ClaudeObservation("user", tuple(blocks))
            elif isinstance(message, ResultMessage):
                keys = ("result", "session_id", "num_turns", "total_cost_usd", "terminal_reason",
                        "usage", "model_usage", "is_error", "errors")
                yield ClaudeObservation("result", data={key: getattr(message, key, None) for key in keys})
