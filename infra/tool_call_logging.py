"""Shared terminal labels and Markdown transcripts for agent tool calls."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable


Progress = Callable[[dict[str, Any]], None] | None


def log_tool_call(progress: Progress, stage: str, server: str, tool: str) -> None:
    if progress is not None:
        stage_label = stage
        if stage.lower().startswith("stage_") and len(stage) == 7:
            stage_label = stage[-1].upper()
        elif len(stage) == 1:
            stage_label = stage.upper()
        progress({
            "stage": stage_label,
            "state": "tool_call",
            "tool_server": server or "MCP",
            "tool_name": tool,
        })


def append_tool_call_markdown(
    path: Path,
    *,
    server: str,
    tool: str,
    inputs: Any,
    outputs: Any,
    call_number: int | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text("# Tool call transcript\n\n", encoding="utf-8")
    label = f"{call_number}. " if call_number is not None else ""
    with path.open("a", encoding="utf-8") as stream:
        stream.write(f"## {label}{server} + {tool}\n\n")
        stream.write("### Input\n\n```json\n")
        stream.write(json.dumps(inputs, indent=2, ensure_ascii=False, default=str))
        stream.write("\n```\n\n### Output\n\n```text\n")
        output_text = outputs if isinstance(outputs, str) else json.dumps(
            outputs, indent=2, ensure_ascii=False, default=str
        )
        stream.write(output_text)
        stream.write("\n```\n\n")

