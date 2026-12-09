"""Create a compact, numbered index for a Stage I solver tool transcript."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


_ASSISTANT_PREVIEW_CHARS = 500
_COMMAND_PREVIEW_CHARS = 1_600
_OUTPUT_PREVIEW_CHARS = 900


def _preview(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= limit:
        return text
    first = (limit * 3) // 4
    last = limit - first
    omitted = len(text) - first - last
    return f"{text[:first]}\n[… {omitted} characters omitted …]\n{text[-last:]}"


def _fenced(text: str, language: str = "") -> str:
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language}\n{text}\n{fence}"


def _tool_result_lines(result: Any) -> list[str]:
    if not isinstance(result, dict):
        return [f"Result: {_preview(result, _OUTPUT_PREVIEW_CHARS)}"]

    details: list[str] = []
    if "returncode" in result:
        details.append(f"Exit code: `{result.get('returncode')}`")
    if "timed_out" in result:
        details.append(f"Timed out: `{bool(result.get('timed_out'))}`")
    if isinstance(result.get("stdout"), str) and result["stdout"]:
        details.extend(["", "Stdout preview:", _fenced(_preview(result["stdout"], _OUTPUT_PREVIEW_CHARS), "text")])
    if isinstance(result.get("stderr"), str) and result["stderr"]:
        details.extend(["", "Stderr preview:", _fenced(_preview(result["stderr"], _OUTPUT_PREVIEW_CHARS), "text")])
    if not details:
        details.append(f"Result: {_preview(result, _OUTPUT_PREVIEW_CHARS)}")
    return details


def build_trial_timeline(transcript_path: Path, output_path: Path, *, trial_index: int) -> Path:
    """Write an ordered Markdown index, retaining references to raw JSON events."""
    payload = json.loads(transcript_path.read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise ValueError(f"solver transcript must be a JSON event array: {transcript_path}")

    requests: dict[str, dict[str, Any]] = {}
    results: dict[str, tuple[int, dict[str, Any]]] = {}
    for event_index, event in enumerate(payload, start=1):
        if not isinstance(event, dict):
            continue
        call_id = event.get("call_id")
        if not isinstance(call_id, str) or not call_id:
            continue
        if event.get("type") == "tool_request":
            requests[call_id] = event
        elif event.get("type") == "tool_result":
            results[call_id] = (event_index, event)

    lines = [
        f"# Trial {trial_index} solver timeline",
        "",
        f"Raw transcript: `solver/{transcript_path.name}`",
        "",
        "This is a deterministic index of recorded agent text and tool activity, not an interpretation of the solver's approach.",
        "Event references are one-based positions in the raw transcript JSON array. Output previews are clipped; inspect the raw event for full content.",
        "",
    ]
    step_number = 0
    for event_index, event in enumerate(payload, start=1):
        if not isinstance(event, dict):
            continue
        event_type = event.get("type")
        if event_type == "assistant_text":
            step_number += 1
            lines.extend([
                f"## Step {step_number}: agent text",
                f"Raw event: `{event_index}`",
                "",
                _fenced(_preview(event.get("text", ""), _ASSISTANT_PREVIEW_CHARS), "text"),
                "",
            ])
        elif event_type == "tool_request":
            step_number += 1
            call_id = event.get("call_id")
            result_pair = results.get(call_id) if isinstance(call_id, str) else None
            result_index, result_event = result_pair if result_pair is not None else (None, None)
            refs = [event_index]
            if result_event is not None:
                if result_index is not None:
                    refs.append(result_index)
            tool_name = event.get("name", "unknown tool")
            heading = f"## Step {step_number}: `{tool_name}`"
            if call_id:
                heading += f" (call ID `{call_id}`)"
            lines.extend([heading, f"Raw events: `{', '.join(map(str, refs))}`", ""])
            tool_input = event.get("input", {})
            if isinstance(tool_input, dict) and isinstance(tool_input.get("cmd"), str):
                lines.extend(["Command:", _fenced(_preview(tool_input["cmd"], _COMMAND_PREVIEW_CHARS), "sh"), ""])
            elif tool_input:
                lines.extend(["Input:", _fenced(_preview(tool_input, _COMMAND_PREVIEW_CHARS), "json"), ""])
            if result_event is None:
                lines.extend(["Tool result was not present in the transcript.", ""])
            else:
                lines.extend(_tool_result_lines(result_event.get("result")))
                if result_event.get("is_error"):
                    lines.append("Tool reported an error.")
                lines.append("")
        elif event_type == "tool":
            # Support transcripts created before call IDs were added.
            step_number += 1
            lines.extend([
                f"## Step {step_number}: `{event.get('name', 'tool')}` (legacy transcript event)",
                f"Raw event: `{event_index}`",
                "",
            ])
            tool_input = event.get("arguments", {})
            if isinstance(tool_input, dict) and isinstance(tool_input.get("cmd"), str):
                lines.extend(["Command:", _fenced(_preview(tool_input["cmd"], _COMMAND_PREVIEW_CHARS), "sh"), ""])
            lines.extend(_tool_result_lines(event.get("result")))
            lines.append("")

    unmatched_results = [
        (index, event) for index, event in enumerate(payload, start=1)
        if isinstance(event, dict) and event.get("type") == "tool_result"
        and event.get("call_id") not in requests
    ]
    for event_index, event in unmatched_results:
        step_number += 1
        lines.extend([
            f"## Step {step_number}: unmatched tool result (call ID `{event.get('call_id')}`)",
            f"Raw event: `{event_index}`",
            "",
            *_tool_result_lines(event.get("result")),
            "",
        ])

    if step_number == 0:
        lines.extend(["No agent text or tool events were recorded.", ""])

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(lines), encoding="utf-8")
    return output_path
