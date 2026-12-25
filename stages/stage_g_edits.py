"""Apply ordered, validated Stage G edits to a copy of the current spec."""
import copy
import re

IMMUTABLE = {"task_id", "category", "subcategory", "solver_must_derive", "solver_is_told"}


def _tokens(path):
    if not isinstance(path, str) or not path.startswith("/") or re.search(r"~(?![01])", path):
        raise ValueError("edit path must be a non-root JSON Pointer")
    return [part.replace("~1", "/").replace("~0", "~") for part in path[1:].split("/")]


def _index(token, length, adding=False):
    if token == "-" and adding:
        return length
    if not re.fullmatch(r"0|[1-9][0-9]*", token):
        raise ValueError(f"invalid array index {token!r}")
    index = int(token)
    if index > length or (index == length and not adding):
        raise ValueError(f"array index out of range: {token}")
    return index


def apply_spec_edits(spec, edits):
    """Return the stitched spec and an audit summary. Inputs are never mutated."""
    if not isinstance(edits, list):
        raise ValueError("Stage G edits must be an array")
    revised = copy.deepcopy(spec)
    changes = []
    for edit in edits:
        if not isinstance(edit, dict) or edit.get("op") not in ("add", "replace", "remove"):
            raise ValueError("each edit needs a valid add, replace, or remove op")
        op = edit["op"]
        matched = "match" in edit
        required = {"op", "path", "reason"} | ({"value"} if op != "remove" else set()) | ({"match"} if matched else set())
        if set(edit) != required or not isinstance(edit["reason"], str) or not edit["reason"].strip():
            raise ValueError("edit fields must match the operation and include a reason")
        parts = _tokens(edit["path"])
        if parts[0] == "history_plan" and len(parts) == 1 and op == "add" and parts[0] not in revised:
            revised["history_plan"] = copy.deepcopy(edit["value"])
            changes.append({"location": "history_plan", "reason": edit["reason"]})
            continue
        if parts[0] not in revised or parts[0] in IMMUTABLE:
            raise ValueError(f"unknown or immutable spec field: {parts[0]}")
        if parts[:2] == ["environment_plan", "files"]:
            if matched:
                selector = edit["match"]
                if not isinstance(selector, dict) or set(selector) != {"path"} or not isinstance(selector["path"], str):
                    raise ValueError("file match must contain a path string")
                if op == "add":
                    raise ValueError("add files using /environment_plan/files/- without a match")
                files = revised["environment_plan"]["files"]
                matches = [i for i, item in enumerate(files) if isinstance(item, dict) and item.get("path") == selector["path"]]
                if len(matches) != 1:
                    raise ValueError(f"file match must identify exactly one file: {selector['path']}")
                parts = parts[:2] + [str(matches[0])] + parts[2:]
            elif parts != ["environment_plan", "files", "-"] or op != "add":
                raise ValueError("target files by match.path; append with /environment_plan/files/-")
        elif matched:
            raise ValueError("match is supported only for environment_plan.files")
        parent = revised
        for token in parts[:-1]:
            if isinstance(parent, list):
                parent = parent[_index(token, len(parent))]
            elif isinstance(parent, dict) and token in parent:
                parent = parent[token]
            else:
                raise ValueError(f"edit path does not exist: {edit['path']}")
        token = parts[-1]
        if isinstance(parent, list):
            index = _index(token, len(parent), op == "add")
            if op == "add":
                parent.insert(index, copy.deepcopy(edit["value"]))
            elif op == "remove":
                parent.pop(index)
            else:
                parent[index] = copy.deepcopy(edit["value"])
        elif isinstance(parent, dict):
            if op != "add" and token not in parent:
                raise ValueError(f"edit path does not exist: {edit['path']}")
            if op == "add" and token in parent:
                raise ValueError(f"use replace for existing field: {edit['path']}")
            if op == "remove":
                del parent[token]
            else:
                parent[token] = copy.deepcopy(edit["value"])
        else:
            raise ValueError(f"edit parent is not a container: {edit['path']}")
        location = "dependency_graph" if parts[0] == "dependency_graph" else edit["path"]
        if matched:
            location = f"{edit['path']} ({edit['match']['path']})"
        changes.append({"location": location, "reason": edit["reason"]})
    files = revised.get("environment_plan", {}).get("files", []) if isinstance(revised.get("environment_plan"), dict) else []
    if isinstance(files, list):
        paths = [item.get("path") for item in files if isinstance(item, dict) and isinstance(item.get("path"), str)]
        if len(paths) != len(set(paths)):
            raise ValueError("environment_plan.files must have unique paths")
    if edits and revised == spec:
        raise ValueError("edits must change the spec")
    return revised, changes
