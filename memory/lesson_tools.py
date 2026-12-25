"""Local tool definitions and dispatch for transferable experience lessons."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from . import lesson_retrieval


def lesson_tool_definitions() -> list[dict[str, Any]]:
    """Return the model-facing schemas used by the authoring SDK."""
    return [
        {
            "name": "get_transferable_lessons",
            "description": "Retrieve individual lessons semantically matching your query, up to 20.",
            "input_schema": {
                "type": "object",
                "properties": {"query": {"type": "string"}, "count": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5}},
                "required": ["query"],
                "additionalProperties": False,
            },
        },
        {
            "name": "get_random_transferable_lessons",
            "description": "Sample individual lessons uniformly across memory, up to 20.",
            "input_schema": {
                "type": "object",
                "properties": {"count": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5}},
                "additionalProperties": False,
            },
        },
    ]


def call_lesson_tool(name: str, arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Execute a locally registered lesson tool."""
    if name == "get_transferable_lessons":
        lessons = lesson_retrieval.get_transferable_lessons(arguments["query"], arguments.get("count", 5))
    elif name == "get_random_transferable_lessons":
        lessons = lesson_retrieval.get_random_transferable_lessons(arguments.get("count", 5))
    else:
        raise ValueError(f"unknown lesson tool: {name}")
    return json.dumps({"lessons": lessons}, ensure_ascii=False), {"server": "experience_memory", "tool": name}


async def call_lesson_tool_async(name: str, arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    # Semantic retrieval can load a model and perform CPU work.
    return await asyncio.to_thread(call_lesson_tool, name, arguments)


def is_lesson_tool(name: str) -> bool:
    return any(tool["name"] == name for tool in lesson_tool_definitions())
