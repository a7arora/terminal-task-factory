"""Validation for private Stage B dependency graphs carried into task specifications."""
from __future__ import annotations

import re
from typing import Any
from infra.json_validation import require_fields, require_nonempty_string, require_type


def validate_dependency_graph(graph: Any) -> None:
    """Check graph structure and compute depth in nodes along the path to the goal.

    Semantic necessity is a design hypothesis and requires later review.
    """
    require_fields(graph, {"nodes", "edges", "goal_id", "depth_rationale"}, "dependency_graph")
    require_nonempty_string(graph["depth_rationale"], "dependency_graph.depth_rationale")
    nodes, edges = graph["nodes"], graph["edges"]
    require_type(nodes, "array", "dependency_graph.nodes")
    require_type(edges, "array", "dependency_graph.edges")
    if len(nodes) < 4:
        raise ValueError("dependency_graph.nodes: expected at least four nodes")
    ids = set()
    for index, node in enumerate(nodes):
        require_fields(node, {"id", "result", "evidence"}, f"dependency_graph.nodes[{index}]")
        for field, value in node.items():
            require_nonempty_string(value, f"dependency_graph.nodes[{index}].{field}")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", node["id"]) or node["id"] in ids:
            raise ValueError("dependency node IDs must be unique identifiers")
        ids.add(node["id"])
    goal = graph["goal_id"]
    if not isinstance(goal, str) or goal not in ids:
        raise ValueError("dependency_graph.goal_id must name a node")
    parents = {key: [] for key in ids}
    seen = set()
    for index, edge in enumerate(edges):
        require_fields(edge, {"from", "to", "necessity", "shortcut_check"}, f"dependency_graph.edges[{index}]")
        for field, value in edge.items():
            require_nonempty_string(value, f"dependency_graph.edges[{index}].{field}")
        source, target = edge["from"], edge["to"]
        if source not in ids or target not in ids or source == target or (source, target) in seen:
            raise ValueError("dependency edges must be unique and connect distinct existing nodes")
        seen.add((source, target))
        parents[target].append(source)
    visiting, depths = set(), {}

    def depth(node: str) -> int:
        if node in visiting:
            raise ValueError("dependency_graph must be acyclic")
        if node in depths:
            return depths[node]
        visiting.add(node)
        value = 1 + max((depth(parent) for parent in parents[node]), default=0)
        visiting.remove(node)
        depths[node] = value
        return value

    goal_depth = depth(goal)
    if set(depths) != ids:
        raise ValueError("every dependency node must contribute to the goal")
    if goal_depth < 4:
        raise ValueError("dependency_graph needs a path of at least four nodes ending at goal_id")


def validate_edge_audit(audit: Any, graph: dict[str, Any], *, allow_revisions: bool = False) -> None:
    """Require an evidence-based review entry for every accepted graph edge."""
    if not isinstance(audit, list):
        raise ValueError("dependency_audit must be an array")
    expected = {(edge["from"], edge["to"]) for edge in graph["edges"]}
    seen = set()
    verdicts = {"supported", "blocked"} | ({"revised"} if allow_revisions else set())
    for index, item in enumerate(audit):
        require_fields(item, {"from", "to", "verdict", "evidence", "shortcut"}, f"dependency_audit[{index}]")
        for field, value in item.items():
            require_nonempty_string(value, f"dependency_audit[{index}].{field}")
        pair = (item["from"], item["to"])
        if pair not in expected or pair in seen or item["verdict"] not in verdicts:
            raise ValueError("dependency_audit has an unknown or duplicate edge or invalid verdict")
        seen.add(pair)
    if seen != expected:
        raise ValueError("dependency_audit must cover every graph edge exactly once")
