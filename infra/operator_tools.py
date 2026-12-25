"""Local, host-scoped difficulty-operator retrieval."""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

_CATALOG = Path(__file__).with_name("operator_catalog.json")
_NAMES = frozenset({"list_operators", "get_operator"})


@lru_cache(maxsize=1)
def _catalog() -> dict[str, Any]:
    return json.loads(_CATALOG.read_text(encoding="utf-8"))


def _category(category: str | None) -> str:
    return category.strip().casefold() if isinstance(category, str) else ""


def available_operators(category: str | None) -> list[dict[str, Any]]:
    """Return shared and matching domain operators for a catalog category."""
    category = _category(category)
    catalog = _catalog()
    if category in {"rst_core", "evolution_agent", "security"} or category not in catalog["categories"]:
        return []
    return [item for item in catalog["operators"] if item["category"] in {"rst_core", "evolution_agent", category}]


def operator_tool_definitions(category: str | None) -> list[dict[str, Any]]:
    if not available_operators(category):
        return []
    return [
        {"name": "list_operators", "description": "List available difficulty operators with their summaries for the assigned category.",
         "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
        {"name": "get_operator", "description": "Retrieve the complete operator definition by its listed ID or name.",
         "input_schema": {"type": "object", "properties": {"name": {"type": "string"}},
                          "required": ["name"], "additionalProperties": False}},
    ]


def is_operator_tool(name: str) -> bool:
    return name in _NAMES


def call_operator_tool(category: str | None, name: str, arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Dispatch locally with the category bound by the host."""
    operators = available_operators(category)
    if not operators:
        raise ValueError("No operators are available for the assigned category")
    if name == "list_operators":
        if arguments:
            raise ValueError("list_operators takes no arguments")
        result = {"category": _category(category), "operators": [
            {key: item[key] for key in ("id", "name", "summary")} for item in operators
        ]}
    elif name == "get_operator":
        if set(arguments) != {"name"} or not isinstance(arguments["name"], str):
            raise ValueError("get_operator requires a name")
        matches = [item for item in operators if arguments["name"] in (item["id"], item["name"])]
        if len(matches) != 1:
            raise ValueError("Operator is not in the assigned category's available list")
        result = matches[0]
    else:
        raise ValueError(f"Unknown operator tool: {name}")
    return json.dumps(result, ensure_ascii=False), {"server": "local_operators", "tool": name}


def sdk_operator_tools(category: str | None, on_call=None) -> list[Any]:
    """Adapt local handlers to the existing Claude SDK tool bridge."""
    from infra.backends.claude import sdk_tool

    tools = []
    for definition in operator_tool_definitions(category):
        name = definition["name"]
        types = {"name": str} if name == "get_operator" else {}

        def make_tool(tool_name, description, input_types):
            @sdk_tool(tool_name, description, input_types)
            async def invoke(args):
                try:
                    output, _ = call_operator_tool(category, tool_name, args)
                    error = False
                except ValueError as exc:
                    output = json.dumps({"error": str(exc)})
                    error = True
                if on_call is not None:
                    on_call(tool_name, args, output)
                return {"content": [{"type": "text", "text": output}], "isError": error}
            return invoke

        tools.append(make_tool(name, definition["description"], types))
    return tools


_OPERATOR_GUIDANCE = (
    "Difficulty operators are reusable patterns for making a realistic task more demanding "
    "and measuring frontier agents' ability to reason, investigate, and verify results. "
    "They describe when a pattern fits, how to build and verify it, and shortcuts it can address. "
    "You SHOULD call list_operators() for the assigned category, then call get_operator(name) "
    "with the listed ID or name for a few promising operators. Read their full definitions "
    "and choose only patterns that fit the task. Use them to create meaningful, fair difficulty "
    "with sufficient evidence, clear deliverables, and objectively checkable outcomes. "
)
_ROLE_GUIDANCE = {
    "B": (
        "After calling list_operators(), explicitly call get_operator(name) for at least five "
        "distinct operators and read their full descriptions before settling on the idea. Include "
        "some operators whose summaries did not initially interest you. Reconsider those patterns "
        "against the general task idea and repository evidence, and try them in the design if they fit. "
        "Aim to select multiple diverse, complementary operators that strengthen different aspects "
        "of the core challenge. Avoid stacking redundant or contrived patterns. Incorporate the "
        "selected patterns into the scenario, environment sketch, and verification approach."
    ),
    "F": (
        "Use the accepted idea to select and apply suitable operators in the specification. "
        "Translate the selected patterns into concrete environment, deliverable, reference-solution, "
        "and grading plans. Keep required information discoverable and acceptance criteria fair."
    ),
    "G": (
        "Review the specification against the task idea and selected operators. Check that the "
        "patterns produce meaningful reasoning work and that the proposed evidence and grading "
        "support it. Preserve the approved information boundary."
    ),
    "G_information": (
        "Use the patterns to assess whether the planned workspace preserves meaningful discovery. "
        "Keep the approved information-boundary arrays unchanged and avoid adding new task goals."
    ),
    "H": (
        "Use the approved specification and relevant operators to guide package implementation. "
        "Build the planned evidence, reference solution, and checks coherently, preserving the "
        "approved task and solver-facing information boundary."
    ),
    "I_judge": (
        "If any solver succeeds, inspect its trace and artifacts to understand which reasoning "
        "steps it completed or bypassed and why the task was manageable. Compare a few operators "
        "against that evidence and recommend specific fitting changes to the reviser when "
        "difficulty needs to increase. Assess validity and fairness independently of solve count. "
        "Record recommendations in the judgment; leave package changes to the reviser."
    ),
    "I_reviser": (
        "Read the judge diagnosis and solver traces first. If successful trials reveal an "
        "opportunity to increase difficulty, select and implement a fitting operator that "
        "addresses the observed reason the task was easy. Update the environment, reference "
        "solution, instructions, and grading checks consistently, then verify the package. "
        "Preserve valid, fair tasks when the evidence does not justify additional difficulty."
    ),
}


def operator_guidance(category: str | None, role: str) -> str:
    """Provide role-specific prompt guidance only when operator tools are available."""
    if not operator_tool_definitions(category):
        return ""
    return "\n\n## Difficulty operators\n\n" + _OPERATOR_GUIDANCE + _ROLE_GUIDANCE[role]
