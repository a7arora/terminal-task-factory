"""Host-side checkout and integrity helpers for pinned task repositories."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any


MAX_SOURCE_REPOSITORY_BYTES = 200 * 1024 * 1024
MAX_SOURCE_FILE_BYTES = 50 * 1024 * 1024


class RepositorySourceError(RuntimeError):
    """Raised when a pinned repository cannot be materialized safely."""


class RepositorySourceLimitError(RepositorySourceError):
    """Raised when a pinned working tree exceeds its configured source cap."""


def stage_e_repository_source(report: dict[str, Any] | None) -> dict[str, Any] | None:
    """Validate Stage E's repository report and return its pinned source identity."""
    if report is None:
        return None
    if not isinstance(report, dict):
        raise RepositorySourceError("Stage E report must be a JSON object")
    selection = report.get("repository_selection")
    if selection is None:
        return None
    if report.get("status") != "inspected" or report.get("passed") is not True:
        raise RepositorySourceError("Stage H requires a successful Stage E repository inventory")
    inventory = report.get("repository_inventory")
    repository = inventory.get("repository") if isinstance(inventory, dict) else None
    source_tree = inventory.get("source_tree") if isinstance(inventory, dict) else None
    if not isinstance(selection, dict) or not isinstance(repository, dict) or not isinstance(source_tree, dict):
        raise RepositorySourceError("Stage E report is missing the pinned repository inventory")
    owner_and_name = selection.get("owner_and_name")
    sha = selection.get("pinned_commit_sha")
    url = selection.get("url")
    if (
        not isinstance(owner_and_name, str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", owner_and_name)
        or not isinstance(sha, str)
        or not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", sha)
        or url != f"https://github.com/{owner_and_name}"
    ):
        raise RepositorySourceError("Stage E repository selection has an invalid URL, owner, or pinned commit")
    expected = {"url": url, "owner_and_name": owner_and_name, "pinned_commit_sha": sha.lower()}
    if any(repository.get(key) != value for key, value in expected.items()):
        raise RepositorySourceError("Stage E repository inventory identity does not match its selection")
    if not isinstance(source_tree.get("tree_sha256"), str):
        raise RepositorySourceError("Stage E report is missing the pinned source-tree checksum")
    return {**expected, **source_tree}


def _run_git(args: list[str], *, timeout: int, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(Path.home())),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    for name in ("GIT_SSH_COMMAND", "GIT_ASKPASS", "SSH_ASKPASS"):
        if name in os.environ:
            env[name] = os.environ[name]
    return subprocess.run(args, cwd=cwd, text=True, capture_output=True, timeout=timeout,
                          check=False, env=env)


def clone_pinned_repository(repository: dict[str, str], destination: Path, *, include_history: bool = False) -> dict[str, str]:
    """Clone and check out exactly the selected commit, including pinned submodules."""
    if shutil.which("git") is None:
        raise RepositorySourceError("git is required to materialize the selected repository")
    url = repository["url"]
    commit = repository["pinned_commit_sha"].lower()
    clone_options = [] if include_history else ["--filter=blob:none"]
    clone = _run_git(["git", "clone", "--no-checkout", *clone_options, url, str(destination)], timeout=600)
    if clone.returncode:
        raise RepositorySourceError(f"could not clone {url}: {clone.stderr[-3000:]}")
    fetch_options = [] if include_history else ["--depth=1"]
    fetched = _run_git(["git", "-C", str(destination), "fetch", *fetch_options, "origin", commit], timeout=600)
    if fetched.returncode:
        raise RepositorySourceError(f"could not fetch pinned commit {commit}: {fetched.stderr[-3000:]}")
    checked = _run_git(["git", "-C", str(destination), "checkout", "--detach", commit], timeout=180)
    if checked.returncode:
        raise RepositorySourceError(f"could not check out pinned commit {commit}: {checked.stderr[-3000:]}")
    head = _run_git(["git", "-C", str(destination), "rev-parse", "HEAD"], timeout=30)
    actual = head.stdout.strip().lower()
    if head.returncode or actual != commit:
        raise RepositorySourceError(f"checked out commit {actual!r}, expected {commit!r}")

    gitmodules = destination / ".gitmodules"
    if gitmodules.is_file():
        submodules = _run_git(["git", "-C", str(destination), "submodule", "update", "--init", "--recursive"], timeout=900)
        if submodules.returncode:
            raise RepositorySourceError(f"could not initialize pinned submodules: {submodules.stderr[-3000:]}")
    return {"url": url, "pinned_commit_sha": commit, "checked_out_commit_sha": actual}


def _safe_symlink_target(path: Path, root: Path) -> str:
    target = os.readlink(path)
    if os.path.isabs(target):
        raise RepositorySourceError(f"repository symlink points to an absolute path: {path.relative_to(root)}")
    resolved = (path.parent / target).resolve(strict=False)
    if not resolved.is_relative_to(root.resolve()):
        raise RepositorySourceError(f"repository symlink escapes the pinned working tree: {path.relative_to(root)}")
    return target


def repository_tree_manifest(
    root: Path,
    *,
    max_total_bytes: int = MAX_SOURCE_REPOSITORY_BYTES,
    max_file_bytes: int = MAX_SOURCE_FILE_BYTES,
) -> dict[str, Any]:
    """Hash every file and safe symlink in a working tree, excluding Git metadata."""
    root = root.resolve()
    entries: list[dict[str, Any]] = []
    total_bytes = 0
    for path in sorted(root.rglob("*")):
        if ".git" in path.relative_to(root).parts:
            continue
        if path.is_dir() and not path.is_symlink():
            continue
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            target = _safe_symlink_target(path, root)
            target_bytes = target.encode("utf-8", errors="surrogateescape")
            size = len(target_bytes)
            if size > max_file_bytes:
                raise RepositorySourceLimitError(
                    f"repository symlink target exceeds {max_file_bytes} bytes: {relative}"
                )
            total_bytes += size
            entries.append({
                "path": relative, "kind": "symlink", "size_bytes": size,
                "target": target, "sha256": hashlib.sha256(target_bytes).hexdigest(),
            })
        elif path.is_file():
            size = path.stat().st_size
            if size > max_file_bytes:
                raise RepositorySourceLimitError(
                    f"repository file exceeds {max_file_bytes} bytes: {relative} ({size} bytes)"
                )
            total_bytes += size
            if total_bytes > max_total_bytes:
                raise RepositorySourceLimitError(
                    f"pinned working tree exceeds {max_total_bytes} bytes ({total_bytes} bytes)"
                )
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            entries.append({
                "path": relative, "kind": "file", "size_bytes": size,
                "executable": bool(path.stat().st_mode & stat.S_IXUSR),
                "sha256": digest.hexdigest(),
            })
    if total_bytes > max_total_bytes:
        raise RepositorySourceLimitError(
            f"pinned working tree exceeds {max_total_bytes} bytes ({total_bytes} bytes)"
        )
    canonical = json.dumps(entries, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "file_count": sum(entry["kind"] == "file" for entry in entries),
        "symlink_count": sum(entry["kind"] == "symlink" for entry in entries),
        "total_bytes": total_bytes,
        "tree_sha256": hashlib.sha256(canonical).hexdigest(),
        "files": entries,
    }


def copy_repository_worktree(source: Path, destination: Path, *, include_history: bool = False) -> None:
    """Copy a checkout, optionally preserving its root Git metadata."""
    if destination.exists():
        raise FileExistsError(f"repository destination already exists: {destination}")
    if include_history and not (source / ".git").is_dir():
        raise RepositorySourceError("repository history requested but root .git directory is missing")

    def ignored(directory: str, names: list[str]) -> set[str]:
        return {".git"} if ".git" in names and not (include_history and Path(directory) == source) else set()

    shutil.copytree(source, destination, symlinks=True, ignore=ignored)
    # Validate after the copy so the destination cannot contain a link escaping
    # the package's dedicated repository subtree.
    repository_tree_manifest(destination)
