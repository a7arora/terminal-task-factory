"""Contracts for files submitted from an isolated solver workspace."""
from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any


def resolve_finish_files(
    workspace: Path,
    files: Any,
    *,
    container_workspace: str = "/workspace",
) -> list[Path]:
    """Map finish tool paths to host files in the mounted deliverable folder.

    Solver tools see the Docker bind mount at ``container_workspace`` while the
    harness sees its host path. Accept only absolute container paths below the
    deliverable directory and reject symlinks before returning host paths.
    """
    if not isinstance(files, list) or not files:
        raise ValueError("finish needs at least one file")

    workspace_root = workspace.resolve()
    deliverable_root = workspace_root / "deliverable"
    if deliverable_root.is_symlink() or not deliverable_root.is_dir():
        raise ValueError("deliverable directory is missing or is a symlink")

    container_root = PurePosixPath(container_workspace)
    container_deliverable = container_root / "deliverable"
    resolved: list[Path] = []
    for value in files:
        if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
            raise ValueError(f"invalid finish file path: {value!r}")
        path = PurePosixPath(value)
        if not path.is_absolute() or any(part in {".", ".."} for part in path.parts):
            raise ValueError(f"finish file must be an absolute deliverable path: {value!r}")
        try:
            relative = path.relative_to(container_deliverable)
        except ValueError as exc:
            raise ValueError(f"finish file is outside {container_deliverable}: {value!r}") from exc
        if not relative.parts:
            raise ValueError(f"finish file must name a file below deliverable: {value!r}")

        candidate = deliverable_root.joinpath(*relative.parts)
        current = deliverable_root
        if current.is_symlink():
            raise ValueError(f"symlink is not allowed in finish file path: {value!r}")
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                raise ValueError(f"symlink is not allowed in finish file path: {value!r}")
        host_path = candidate.resolve()
        if not host_path.is_relative_to(deliverable_root) or not host_path.is_file():
            raise ValueError(f"not an existing deliverable file: {value!r}")
        resolved.append(host_path)
    return resolved
