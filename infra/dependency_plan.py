"""Validate structured Stage F dependency declarations."""
from __future__ import annotations

import re
from typing import Any

_OS_NAME = re.compile(r"[a-z0-9][a-z0-9.+-]*")
_PY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+!_~:-]*")
_EXEC = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
_IMPORT = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")


def parse_dependencies(entries: Any, scope: str) -> dict[str, list[str]]:
    """Translate validated package records into install targets and checks."""
    if not isinstance(entries, dict) or set(entries) != {"python", "os"}:
        raise ValueError(f"{scope} must contain exactly python and os arrays")
    result = {key: set() for key in ("apt", "pip", "executables", "imports", "distributions")}
    for kind in ("python", "os"):
        if not isinstance(entries[kind], list):
            raise ValueError(f"{scope}.{kind} must be an array")
        seen = {}
        for entry in entries[kind]:
            fields = {"package", "version", "executables"} | ({"imports"} if kind == "python" else set())
            if not isinstance(entry, dict) or set(entry) != fields:
                raise ValueError(f"{scope}.{kind}: dependency must contain exactly {sorted(fields)}")
            name, version = entry["package"], entry["version"]
            pattern = _OS_NAME if kind == "os" else _PY_NAME
            if not isinstance(name, str) or not pattern.fullmatch(name):
                raise ValueError(f"{scope}: invalid package name {name!r}")
            if not isinstance(version, str) or (version and not _VERSION.fullmatch(version)):
                raise ValueError(f"{scope}: invalid version {version!r}")
            if kind == "python" and not version:
                raise ValueError(f"{scope}: Python packages require an exact version")
            for key, regex in (("executables", _EXEC), ("imports", _IMPORT)):
                values = entry.get(key, [])
                if not isinstance(values, list) or any(not isinstance(v, str) or not regex.fullmatch(v) for v in values):
                    raise ValueError(f"{scope}: invalid {key} for {name}")
                result[key].update(values)
            identity = re.sub(r"[-_.]+", "-", name.lower())
            if identity in seen and seen[identity] != entry:
                raise ValueError(f"{scope}: conflicting declarations for {name}")
            seen[identity] = entry
            if kind == "os":
                result["apt"].add(name + ("=" + version if version else ""))
            else:
                requirement = name + "==" + version
                result["pip"].add(requirement)
                result["distributions"].add(requirement)
    return {key: sorted(values) for key, values in result.items()}


def parse_environment_plan(plan: dict) -> dict[str, dict[str, list[str]]]:
    return {
        scope: parse_dependencies(plan[scope]["dependencies"], f"environment_plan.{scope}.dependencies")
        for scope in ("authoring", "solver")
    }
