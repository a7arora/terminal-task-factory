"""Deterministically extract a single JSON object from an agent response."""
from __future__ import annotations

import json
from typing import Any


class JSONResponseAmbiguityError(ValueError):
    """Raised when a response contains more than one standalone JSON value."""


def parse_json_object_response(text: str, *, source: str = "agent response") -> dict[str, Any]:
    """Parse one JSON object, allowing surrounding prose or Markdown fences.

    A strict full-response JSON parse is preferred. Otherwise, scan for complete
    top-level JSON objects/arrays with ``raw_decode``. Nested objects are skipped
    as part of their containing value. Multiple standalone values are rejected
    rather than choosing one by position, so a quoted example plus a final answer
    cannot silently select the wrong payload.

    The caller remains responsible for validating the object's stage-specific
    schema and semantics.
    """
    if not isinstance(text, str):
        raise TypeError(f"{source} must be text")

    stripped = text.strip()
    if not stripped:
        raise ValueError(f"{source} is empty; expected one JSON object")

    try:
        value = json.loads(stripped)
    except json.JSONDecodeError as strict_error:
        decoder = json.JSONDecoder()
        candidates: list[tuple[int, int, Any]] = []
        cursor = 0
        scan_attempts = 0
        while cursor < len(text):
            object_start = text.find("{", cursor)
            array_start = text.find("[", cursor)
            starts = [position for position in (object_start, array_start) if position >= 0]
            if not starts:
                break
            start = min(starts)
            scan_attempts += 1
            if scan_attempts > 512:
                raise ValueError(
                    f"{source} contains too many JSON-like starts to extract safely"
                ) from strict_error
            try:
                candidate, end = decoder.raw_decode(text, start)
            except json.JSONDecodeError:
                cursor = start + 1
                continue
            candidates.append((start, end, candidate))
            cursor = end

        if not candidates:
            raise strict_error
        if len(candidates) != 1:
            locations = ", ".join(str(start) for start, _, _ in candidates[:8])
            suffix = "…" if len(candidates) > 8 else ""
            raise JSONResponseAmbiguityError(
                f"{source} contains {len(candidates)} standalone JSON values "
                f"(starting at character offsets {locations}{suffix}); expected exactly one"
            ) from strict_error
        _, _, value = candidates[0]

    if not isinstance(value, dict):
        raise ValueError(f"{source} must contain a JSON object")
    return value
