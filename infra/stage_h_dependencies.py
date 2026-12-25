"""Persist and merge Stage H agent dependency additions."""
from __future__ import annotations

import copy
import json
from pathlib import Path

from infra.dependency_plan import parse_dependencies, parse_environment_plan

MAX_REQUESTS = 8
SCOPES = ("authoring", "solver")


def effective_environment_plan(plan: dict, output_dir: Path) -> dict:
    path = output_dir / "dependency-requests.json"
    result = {scope: copy.deepcopy(plan[scope]) for scope in SCOPES}
    if path.exists():
        requests = json.loads(path.read_text(encoding="utf-8"))["requests"]
        for request in requests:
            _merge(result, request["scope"], request["type"], request["dependency"])
    parse_environment_plan(result)
    return result


def _merge(plan: dict, scope: str, kind: str, dependency: dict) -> None:
    scopes = SCOPES if scope == "both" else (scope,)
    for target in scopes:
        entries = plan[target]["dependencies"][kind]
        if dependency not in entries:
            entries.append(copy.deepcopy(dependency))
    parse_environment_plan(plan)


def apply_reviser_solver_requests(plan: dict | None, request_dir: Path) -> dict | None:
    """Apply only solver-facing reviser additions to the published package plan."""
    path = request_dir / "dependency-requests.json"
    if not path.exists():
        return copy.deepcopy(plan)
    requests = json.loads(path.read_text(encoding="utf-8"))["requests"]
    relevant = [request for request in requests if request["scope"] in ("solver", "both")]
    if not relevant:
        return copy.deepcopy(plan)
    result = copy.deepcopy(plan) if plan is not None else {
        scope: {"dependencies": {"python": [], "os": []}} for scope in SCOPES
    }
    for request in relevant:
        _merge(result, "solver", request["type"], request["dependency"])
    return result


class DependencyRequests:
    def __init__(self, plan: dict, output_dir: Path):
        self.plan = plan
        self.path = output_dir / "dependency-requests.json"

    def propose(self, scope: str, kind: str, dependency: dict, reason: str) -> dict:
        if scope not in (*SCOPES, "both") or kind not in ("python", "os"):
            raise ValueError("scope must be authoring, solver, or both; type must be python or os")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("a reason for the dependency is required")
        parse_dependencies({"python": [dependency] if kind == "python" else [],
                            "os": [dependency] if kind == "os" else []}, "dependency request")
        current = effective_environment_plan(self.plan, self.path.parent)
        candidate = copy.deepcopy(current)
        _merge(candidate, scope, kind, dependency)
        requests = self.read()
        if candidate == current:
            return {"unchanged": True, "plan": current, "requests": requests}
        if self.attempts() >= MAX_REQUESTS:
            raise ValueError(f"Stage H dependency request limit ({MAX_REQUESTS}) reached")
        request = {"scope": scope, "type": kind, "dependency": dependency, "reason": reason.strip()}
        return {"unchanged": False, "plan": candidate, "requests": [*requests, request]}

    def read(self) -> list:
        if not self.path.exists():
            return []
        return json.loads(self.path.read_text(encoding="utf-8"))["requests"]

    def attempts(self) -> int:
        if not self.path.exists():
            return 0
        state = json.loads(self.path.read_text(encoding="utf-8"))
        return state.get("attempts", len(state["requests"]))

    def _write(self, requests: list, attempts: int) -> None:
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"requests": requests, "attempts": attempts}, indent=2) + "\n", encoding="utf-8")
        temporary.replace(self.path)

    def record_attempt(self) -> None:
        self._write(self.read(), self.attempts() + 1)

    def commit(self, proposal: dict) -> None:
        self._write(proposal["requests"], self.attempts())
