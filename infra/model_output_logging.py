"""Preserve model outputs and estimate their output-token composition."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def _field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _tool_text_length(call: dict[str, Any]) -> int:
    return len(_json_text({"name": call.get("name"), "arguments": call.get("arguments")}))


def proportional_token_estimate(
    total_output_tokens: int | None,
    response_text: str,
    reasoning_content: str,
    tool_calls: list[dict[str, Any]],
) -> dict[str, Any]:
    """Allocate provider output tokens by Unicode character count, preserving the total."""
    lengths = {
        "response": len(response_text),
        "reasoning": len(reasoning_content),
        "tool_calls": sum(_tool_text_length(call) for call in tool_calls),
    }
    valid_total = (
        total_output_tokens if isinstance(total_output_tokens, int)
        and not isinstance(total_output_tokens, bool) and total_output_tokens >= 0
        else None
    )
    estimates = {key: None for key in lengths}
    per_tool: list[int | None] = [None] * len(tool_calls)
    total_length = sum(lengths.values())
    if valid_total is not None and total_length > 0:
        exact = {key: valid_total * length / total_length for key, length in lengths.items()}
        estimates = {key: int(value) for key, value in exact.items()}
        remaining = valid_total - sum(estimates.values())
        for key in sorted(lengths, key=lambda item: (-(exact[item] - estimates[item]), item))[:remaining]:
            estimates[key] += 1

        tool_lengths = [_tool_text_length(call) for call in tool_calls]
        tool_total = sum(tool_lengths)
        if tool_total:
            tool_exact = [estimates["tool_calls"] * length / tool_total for length in tool_lengths]
            per_tool = [int(value) for value in tool_exact]
            tool_remaining = estimates["tool_calls"] - sum(per_tool)
            for index in sorted(range(len(tool_calls)), key=lambda item: (-(tool_exact[item] - per_tool[item]), item))[:tool_remaining]:
                per_tool[index] += 1

    return {
        "method": "estimated_by_unicode_character_length_proportions",
        "provider_reported_output_tokens": valid_total,
        "text_lengths_characters": lengths,
        "estimated_output_tokens": estimates,
        "per_tool_call_estimated_output_tokens": per_tool,
        "unallocated_output_tokens": valid_total if valid_total is not None and total_length == 0 else 0,
    }


def _anthropic_parts(blocks: list[Any]) -> tuple[str, str, list[dict[str, Any]]]:
    response_parts: list[str] = []
    reasoning_parts: list[str] = []
    tools: list[dict[str, Any]] = []
    for block in blocks:
        kind = str(_field(block, "type", "unknown"))
        if kind == "text":
            response_parts.append(str(_field(block, "text", "") or ""))
        elif kind in {"thinking", "reasoning"}:
            reasoning_parts.append(str(_field(block, "thinking", _field(block, "text", "")) or ""))
        elif kind == "tool_use":
            tools.append({
                "id": _field(block, "id"),
                "name": _field(block, "name"),
                "arguments": _field(block, "input", {}),
            })
        elif kind == "redacted_thinking":
            reasoning_parts.append("[redacted reasoning content]")
    return "\n".join(response_parts), "\n".join(reasoning_parts), tools


def model_output_record(
    *, model: str | None,
    stage: str | None,
    call_index: int | str | None,
    total_output_tokens: int | None,
    response_text: str = "",
    reasoning_content: str = "",
    tool_calls: list[dict[str, Any]] | None = None,
    usage: Any = None,
    source: str | None = None,
    stop_reason: str | None = None,
) -> dict[str, Any]:
    tools = [dict(call) for call in (tool_calls or [])]
    allocation = proportional_token_estimate(total_output_tokens, response_text, reasoning_content, tools)
    for call, estimate in zip(tools, allocation["per_tool_call_estimated_output_tokens"]):
        call["estimated_output_tokens"] = estimate
    return {
        "event": "model_output",
        "model": model,
        "stage": stage,
        "call_index": call_index,
        "source": source,
        "response_text": response_text,
        "reasoning_content": reasoning_content,
        "tool_calls": tools,
        "usage": usage if isinstance(usage, dict) else (vars(usage) if usage is not None and hasattr(usage, "__dict__") else usage),
        "stop_reason": stop_reason,
        "output_token_estimate": allocation,
    }


def record_anthropic_output(
    *, model: str | None,
    stage: str | None,
    call_index: int | str | None,
    response: Any,
    path: Path | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    blocks = list(_field(response, "content", []) or [])
    text, reasoning, tools = _anthropic_parts(blocks)
    usage = _field(response, "usage", {}) or {}
    output_tokens = _field(usage, "output_tokens")
    record = model_output_record(
        model=model, stage=stage, call_index=call_index,
        total_output_tokens=output_tokens, response_text=text,
        reasoning_content=reasoning, tool_calls=tools, usage=usage, source=source,
        stop_reason=_field(response, "stop_reason"),
    )
    append_model_output(path, record)
    return record


def record_openai_output(
    *, model: str | None,
    stage: str | None,
    call_index: int | str | None,
    message: Any,
    usage: Any,
    path: Path | None = None,
    source: str | None = None,
    stop_reason: str | None = None,
) -> dict[str, Any]:
    content = _field(message, "content", "") or ""
    if isinstance(content, list):
        content = "\n".join(str(_field(item, "text", "") or "") for item in content)
    calls = []
    for call in _field(message, "tool_calls", []) or []:
        function = _field(call, "function", {}) or {}
        arguments = _field(function, "arguments", {})
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except (TypeError, ValueError):
                pass
        calls.append({"id": _field(call, "id"), "name": _field(function, "name"), "arguments": arguments})
    usage_dict = usage if isinstance(usage, dict) else {}
    output_tokens = usage_dict.get("completion_tokens", usage_dict.get("output_tokens"))
    record = model_output_record(
        model=model, stage=stage, call_index=call_index,
        total_output_tokens=output_tokens, response_text=str(content),
        reasoning_content=str(_field(message, "reasoning_content", "") or ""),
        tool_calls=calls, usage=usage_dict, source=source, stop_reason=stop_reason,
    )
    append_model_output(path, record)
    return record


def append_model_output(path: Path | None, record: dict[str, Any]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
