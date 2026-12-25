"""Validate judge assessments independently of deterministic rubric results."""
from typing import Any


def validate_objective_assessments(value: Any, trial_count: int = 3) -> None:
    if not isinstance(value, list) or len(value) != trial_count:
        raise ValueError(f"objective_assessments must contain {trial_count} trials")
    seen = set()
    for item in value:
        if not isinstance(item, dict) or set(item) != {"trial_index", "status", "evidence"}:
            raise ValueError("each objective assessment needs trial_index, status, and evidence")
        index = item["trial_index"]
        if type(index) is not int or not 1 <= index <= trial_count or index in seen:
            raise ValueError("objective assessment trial_index must be unique and in range")
        seen.add(index)
        if item["status"] not in ("solved", "not_solved", "indeterminate"):
            raise ValueError("objective assessment status must be solved, not_solved, or indeterminate")
        evidence = item["evidence"]
        if not isinstance(evidence, list) or not evidence:
            raise ValueError("objective assessment needs evidence")
        for entry in evidence:
            if not isinstance(entry, dict) or set(entry) != {"source", "reference", "quote_or_value"} or any(
                not isinstance(v, str) or not v.strip() for v in entry.values()
            ):
                raise ValueError("objective assessment evidence needs source, reference, and quote_or_value")


def substantive_solve_count(value: Any, trial_count: int = 3) -> int:
    validate_objective_assessments(value, trial_count)
    if any(item["status"] == "indeterminate" for item in value):
        raise ValueError("objective completion is indeterminate; automatic difficulty routing requires review")
    return sum(item["status"] == "solved" for item in value)
