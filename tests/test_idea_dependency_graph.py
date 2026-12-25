import copy

import pytest

from stages.idea_dependency_graph import validate_dependency_graph


@pytest.fixture
def graph():
    return {
        "nodes": [
            {"id": name, "result": f"result {name}", "evidence": f"evidence {name}"}
            for name in ("a", "b", "c", "d", "e")
        ],
        "edges": [
            {"from": source, "to": target, "necessity": "required input", "shortcut_check": "no direct source"}
            for source, target in (("a", "b"), ("a", "c"), ("b", "d"), ("c", "d"), ("d", "e"))
        ],
        "goal_id": "e",
        "depth_rationale": "a to b to d to e, with c joining at d",
    }


def test_branching_graph_has_four_node_path(graph):
    validate_dependency_graph(graph)


def test_wide_graph_does_not_count_as_deep(graph):
    graph["edges"] = [
        {"from": source, "to": "e", "necessity": "input", "shortcut_check": "check"}
        for source in ("a", "b", "c", "d")
    ]
    with pytest.raises(ValueError, match="four nodes"):
        validate_dependency_graph(graph)


def test_cycle_rejected(graph):
    graph["edges"].append({"from": "e", "to": "a", "necessity": "input", "shortcut_check": "check"})
    with pytest.raises(ValueError, match="acyclic"):
        validate_dependency_graph(graph)


def test_orphan_rejected(graph):
    graph["nodes"].append({"id": "unused", "result": "unused", "evidence": "none"})
    with pytest.raises(ValueError, match="contribute"):
        validate_dependency_graph(graph)


def test_duplicate_edge_rejected(graph):
    graph["edges"].append(copy.deepcopy(graph["edges"][0]))
    with pytest.raises(ValueError, match="unique"):
        validate_dependency_graph(graph)


def test_missing_edge_critique_rejected(graph):
    del graph["edges"][0]["shortcut_check"]
    with pytest.raises(ValueError, match="shortcut_check"):
        validate_dependency_graph(graph)


def test_edge_audit_requires_complete_coverage(graph):
    from stages.idea_dependency_graph import validate_edge_audit

    audit = [
        {"from": edge["from"], "to": edge["to"], "verdict": "supported",
         "evidence": "planned input", "shortcut": "no direct answer"}
        for edge in graph["edges"]
    ]
    validate_edge_audit(audit, graph)
    with pytest.raises(ValueError, match="every graph edge"):
        validate_edge_audit(audit[:-1], graph)
    audit[0]["verdict"] = "revised"
    with pytest.raises(ValueError, match="verdict"):
        validate_edge_audit(audit, graph)
    validate_edge_audit(audit, graph, allow_revisions=True)
