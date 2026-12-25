import asyncio
import json

import pytest

from memory import lesson_retrieval
from memory.lesson_tools import (
    call_lesson_tool,
    call_lesson_tool_async,
    is_lesson_tool,
    lesson_tool_definitions,
)
from stages.stage_h._generation_claude import _package_tool_definitions


def test_lesson_tools_are_registered_for_authoring_and_package_stages():
    names = {tool["name"] for tool in lesson_tool_definitions()}
    assert names == {"get_transferable_lessons", "get_random_transferable_lessons"}
    assert names <= {tool["name"] for tool in _package_tool_definitions()}
    assert all(is_lesson_tool(name) for name in names)
    assert not is_lesson_tool("get_reference_task")


def test_local_semantic_dispatch(monkeypatch):
    calls = []

    def retrieve(query, count=5):
        calls.append((query, count))
        return ["A lesson."]

    monkeypatch.setattr(lesson_retrieval, "get_transferable_lessons", retrieve)
    output, metadata = asyncio.run(call_lesson_tool_async(
        "get_transferable_lessons", {"query": "example"}
    ))
    assert calls == [("example", 5)]
    assert json.loads(output) == {"lessons": ["A lesson."]}
    assert metadata == {"server": "experience_memory", "tool": "get_transferable_lessons"}


def test_local_random_dispatch_and_unknown_tool(monkeypatch):
    monkeypatch.setattr(lesson_retrieval, "get_random_transferable_lessons", lambda count: [str(count)])
    output, _ = call_lesson_tool("get_random_transferable_lessons", {"count": 3})
    assert json.loads(output) == {"lessons": ["3"]}
    with pytest.raises(ValueError, match="unknown lesson tool"):
        call_lesson_tool("missing", {})
