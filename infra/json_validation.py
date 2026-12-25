"""Actionable diagnostics for JSON response contracts."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from typing import Any, Iterable


class JSONValidationError(ValueError):
    """A response violates a JSON contract at a specific location."""


@dataclass(frozen=True)
class ValidationIssue:
    path: str
    code: str
    message: str
    expected: Any = None
    actual: Any = None


class JSONResponseValidationError(JSONValidationError):
    def __init__(self, issues: list[ValidationIssue]):
        self.issues = tuple(issues)
        super().__init__("JSON validation failed:\n" + "\n".join(
            f"- {issue.path}: {issue.message}" for issue in issues
        ) + "\nStructured issues: " + json.dumps([asdict(issue) for issue in issues], ensure_ascii=False))


@dataclass(frozen=True)
class Schema:
    kind: str | None = None
    fields: dict[str, Schema] | None = None
    items: Schema | None = None
    nullable: bool = False
    nonempty: bool = False
    choices: frozenset[str] | None = None
    allow_extra: bool = False
    optional_fields: dict[str, Schema] | None = None


def collect_issues(value: Any, schema: Schema, path: str = "$") -> list[ValidationIssue]:
    """Visit every independent branch, skipping children of invalid containers."""
    issues: list[ValidationIssue] = []
    if schema.kind is None or (value is None and schema.nullable):
        return issues
    actual = json_type(value)
    if schema.kind == "integer" and type(value) is int:
        actual = "integer"
    if actual != schema.kind:
        return [ValidationIssue(path, "type", f"expected {schema.kind}, got {actual}", schema.kind, actual)]
    if schema.nonempty and not value:
        issues.append(ValidationIssue(path, "empty", f"expected non-empty {schema.kind}", f"non-empty {schema.kind}", actual))
    elif schema.nonempty and schema.kind == "string" and not value.strip():
        issues.append(ValidationIssue(path, "empty", "expected non-empty string", "non-empty string", "blank string"))
    if schema.choices is not None and value not in schema.choices:
        issues.append(ValidationIssue(path, "choice", f"expected one of {sorted(schema.choices)}, got {value!r}", sorted(schema.choices), value))
    if schema.fields is not None:
        optional = schema.optional_fields or {}
        for field in sorted(schema.fields.keys() - value.keys()):
            issues.append(ValidationIssue(f"{path}.{field}", "missing_field", f"missing field: {field}", "present", "absent"))
        for field in sorted(value.keys() - schema.fields.keys() - optional.keys()) if not schema.allow_extra else ():
            issues.append(ValidationIssue(f"{path}.{field}", "extra_field", f"extra field: {field}", "absent", "present"))
        for field, child in schema.fields.items():
            if field in value:
                issues.extend(collect_issues(value[field], child, f"{path}.{field}"))
        for field, child in optional.items():
            if field in value:
                issues.extend(collect_issues(value[field], child, f"{path}.{field}"))
    if schema.items is not None:
        for index, item in enumerate(value):
            issues.extend(collect_issues(item, schema.items, f"{path}[{index}]"))
    return issues


def validate_response_schema(value: Any, schema: Schema) -> None:
    issues = collect_issues(value, schema)
    if issues:
        raise JSONResponseValidationError(issues)


def validate_checks(checks: Iterable[tuple[str, Any]]) -> None:
    """Collect independent semantic checks after their structural inputs are valid."""
    issues = []
    for path, check in checks:
        try:
            check()
        except ValueError as exc:
            issues.append(ValidationIssue(path, "semantic", str(exc)))
    if issues:
        raise JSONResponseValidationError(issues)


def require_equal(actual: Any, expected: Any, message: str) -> None:
    if actual != expected:
        raise ValueError(message)


def json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    if isinstance(value, str):
        return "string"
    return "number"


def require_type(value: Any, expected: str, path: str) -> None:
    actual = json_type(value)
    if actual != expected:
        raise JSONValidationError(f"{path}: expected {expected}, got {actual}")


def require_fields(value: Any, fields: Iterable[str], path: str) -> None:
    """Report both missing and unexpected keys in a deterministic order."""
    require_type(value, "object", path)
    expected = set(fields)
    actual = set(value)
    errors = [f"missing field: {field}" for field in sorted(expected - actual)]
    errors.extend(f"extra field: {field}" for field in sorted(actual - expected))
    if errors:
        raise JSONValidationError(f"{path}: " + "; ".join(errors))


def require_string_array(value: Any, path: str, *, nonempty: bool = False) -> None:
    require_type(value, "array", path)
    if nonempty and not value:
        raise JSONValidationError(f"{path}: expected a non-empty array")
    for index, item in enumerate(value):
        require_type(item, "string", f"{path}[{index}]")
        if nonempty and not item.strip():
            raise JSONValidationError(f"{path}[{index}]: expected a non-empty string")


def require_nonempty_string(value: Any, path: str) -> None:
    require_type(value, "string", path)
    if not value.strip():
        raise JSONValidationError(f"{path}: expected a non-empty string")
