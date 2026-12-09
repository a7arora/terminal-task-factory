"""Read-only MCP server for TaskForge experience cards."""
from __future__ import annotations

import os
from typing import Any

from mcp.server.fastmcp import FastMCP

from .experience_memory import get_card, list_card_previews, search_cards

mcp = FastMCP("taskforge-experience-memory")


def _path() -> str:
    return os.environ["TASKFORGE_EXPERIENCE_MEMORY"]


@mcp.tool()
def list_experience_card_previews(offset: int = 0, limit: int = 100) -> dict[str, Any]:
    """Browse all prior task titles and short experience summaries. Page through the full index, then use get_experience_card to inspect selected lessons."""
    return list_card_previews(_path(), offset=offset, limit=limit)


@mcp.tool()
def search_experience_cards(
    category: str = "", subcategory: str = "", behaviors: list[str] | None = None,
    query: str = "", limit: int = 5, cross_topic: bool = True,
) -> dict[str, Any]:
    """Find relevant prior task-design lessons by topic, free-text concept, and reasoning behavior. Cross-topic lessons are included by default to encourage transfer."""
    cards = search_cards(
        _path(), category=category or None, subcategory=subcategory or None,
        behaviors=behaviors, query=query or None, limit=limit, cross_topic=cross_topic,
    )
    return {"count": len(cards), "cards": cards}


@mcp.tool()
def get_experience_card(card_id: str) -> dict[str, Any]:
    """Read one previously selected experience card by its stable ID."""
    return get_card(_path(), card_id)


if __name__ == "__main__":
    mcp.run()
