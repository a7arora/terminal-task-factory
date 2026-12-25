"""Stage E: inspect a pinned repository and summarize its tracked text files."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from infra.repository_source import RepositorySourceError, clone_pinned_repository, repository_tree_manifest


class RepositoryInspectionError(RuntimeError):
    """Raised when the selected pinned repository cannot be inspected."""


SKIPPED_DIRECTORY_NAMES = {
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "vendor",
    "third_party", "third-party", "dist", "build", "coverage", "target",
    "__pycache__", ".next", ".tox", "generated", "generated_files",
}
GENERATED_NAME_PATTERNS = (".min.js", ".min.css", "_generated.", ".generated.")
MAX_DESCRIPTION_FILE_BYTES = 256 * 1024
MAX_DESCRIBED_FILES = 300
MAX_DESCRIPTION_CHARS = 480
MAX_README_CHARS = 2400

LANGUAGES = {
    ".py": "Python", ".pyi": "Python typing stub", ".js": "JavaScript",
    ".jsx": "JavaScript/React", ".ts": "TypeScript", ".tsx": "TypeScript/React",
    ".go": "Go", ".rs": "Rust", ".java": "Java", ".kt": "Kotlin",
    ".c": "C", ".h": "C header", ".cc": "C++", ".cpp": "C++",
    ".hpp": "C++ header", ".cs": "C#", ".rb": "Ruby", ".php": "PHP",
    ".swift": "Swift", ".sh": "Shell", ".bash": "Shell", ".sql": "SQL",
    ".md": "Markdown", ".rst": "reStructuredText", ".toml": "TOML",
    ".yaml": "YAML", ".yml": "YAML", ".json": "JSON", ".xml": "XML",
    ".html": "HTML", ".css": "CSS", ".scss": "SCSS", ".txt": "text",
}
SYMBOL_PATTERN = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?(?:def|class|function|func|fn|pub\s+fn|type|interface|struct|enum)\s+([A-Za-z_$][\w$]*)",
    re.MULTILINE,
)


def _repo_identity(idea: dict[str, Any]) -> dict[str, str] | None:
    selection = idea.get("repository_selection")
    if selection is None:
        return None
    if not isinstance(selection, dict):
        raise ValueError("repository_selection must be null or an object")
    owner_and_name = selection.get("owner_and_name")
    sha = selection.get("pinned_commit_sha")
    url = selection.get("url")
    if not isinstance(owner_and_name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", owner_and_name):
        raise ValueError("repository_selection.owner_and_name must be owner/repo")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", sha):
        raise ValueError("repository_selection.pinned_commit_sha must be a full commit SHA")
    expected_url = f"https://github.com/{owner_and_name}"
    if url != expected_url:
        raise ValueError("repository_selection.url must match the canonical public GitHub URL")
    return {"url": expected_url, "owner_and_name": owner_and_name, "pinned_commit_sha": sha.lower()}


def _excluded_path(relative: str) -> str | None:
    path = Path(relative)
    if any(part.casefold() in SKIPPED_DIRECTORY_NAMES for part in path.parts[:-1]):
        return "generated, vendored, or environment directory"
    filename = path.name.casefold()
    if any(pattern in filename for pattern in GENERATED_NAME_PATTERNS):
        return "generated or minified file"
    return None


def _language(path: str) -> str:
    name = Path(path).name
    if name in {"Makefile", "Dockerfile", "GNUmakefile"}:
        return name
    return LANGUAGES.get(Path(path).suffix.lower(), "text or unclassified")


def _readme_summary(root: Path, tracked_paths: list[str]) -> str | None:
    candidates = [path for path in tracked_paths if Path(path).name.lower() in {"readme", "readme.md", "readme.rst", "readme.txt"}]
    for relative in candidates:
        path = root / relative
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        useful = [line for line in lines if not line.startswith(("#", "!["))]
        summary = " ".join(useful[:5]) or " ".join(lines[:5])
        return summary[:MAX_README_CHARS]
    return None


def _describe_text_file(relative: str, content: str) -> dict[str, Any]:
    lines = content.splitlines()
    language = _language(relative)
    symbols: list[str] = []
    module_doc = ""
    if relative.lower().endswith(".py"):
        try:
            tree = ast.parse(content)
            module_doc = ast.get_docstring(tree) or ""
            symbols = [
                node.name for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            ][:10]
        except (SyntaxError, ValueError):
            symbols = SYMBOL_PATTERN.findall(content)[:10]
    else:
        symbols = SYMBOL_PATTERN.findall(content)[:10]

    if Path(relative).name.lower().startswith(("test_", "tests.", "test-")) or "tests/" in relative.lower():
        role = "test source"
    elif Path(relative).name.lower() in {"readme", "readme.md", "readme.rst", "readme.txt"}:
        role = "project documentation"
    elif Path(relative).name.lower() in {"pyproject.toml", "package.json", "go.mod", "cargo.toml", "requirements.txt", "pom.xml", "makefile", "dockerfile"}:
        role = "project or build configuration"
    elif language in {"JSON", "TOML", "YAML"}:
        role = "structured configuration or data"
    else:
        role = f"{language} file"

    clues: list[str] = []
    if module_doc.strip():
        clues.append("module docstring: " + " ".join(module_doc.split()))
    else:
        leading: list[str] = []
        for line in lines:
            stripped = line.strip()
            if not stripped:
                if leading:
                    break
                continue
            if stripped.startswith(("#", "//", "/*", "*", "<!--", "\"\"\"", "'''")):
                leading.append(stripped.strip("#/*> \t\"'"))
                if len(leading) == 2:
                    break
                continue
            if leading:
                break
            if relative.lower().endswith((".md", ".rst", ".txt")):
                leading.append(stripped.lstrip("# "))
                if len(leading) == 2:
                    break
            else:
                break
        if leading:
            clues.append("leading description: " + " ".join(leading))
    if symbols:
        clues.append("top-level symbols: " + ", ".join(symbols))
    if not clues:
        meaningful = [line.strip() for line in lines if line.strip()][:2]
        if meaningful:
            clues.append("opening content: " + " | ".join(meaningful))
    description = f"{role}; {len(lines)} lines."
    if clues:
        description += " " + " ".join(clues)
    return {
        "path": relative,
        "language": language,
        "size_bytes": len(content.encode("utf-8")),
        "line_count": len(lines),
        "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "description": description[:MAX_DESCRIPTION_CHARS],
    }


def _inspect_repository(root: Path, identity: dict[str, str]) -> dict[str, Any]:
    def collect_tracked(checkout: Path, prefix: str = "") -> list[str]:
        listed = subprocess.run(
            ["git", "-C", str(checkout), "ls-files", "-z"], capture_output=True,
            timeout=30, check=False,
        )
        if listed.returncode:
            error = listed.stderr.decode("utf-8", errors="replace")
            raise RepositoryInspectionError(f"could not list pinned repository files: {error[-2000:]}")
        paths = [os.fsdecode(item) for item in listed.stdout.split(b"\x00") if item]
        result: list[str] = []
        for relative in paths:
            full = f"{prefix}/{relative}" if prefix else relative
            result.append(full)
            submodule_root = checkout / relative
            if submodule_root.is_dir() and (submodule_root / ".git").exists():
                result.extend(collect_tracked(submodule_root, full))
        return result

    tracked = sorted(collect_tracked(root))
    descriptions: list[dict[str, Any]] = []
    omitted: dict[str, int] = {}
    for relative in tracked:
        exclusion = _excluded_path(relative)
        if exclusion:
            omitted[exclusion] = omitted.get(exclusion, 0) + 1
            continue
        path = root / relative
        if path.is_dir():
            # Submodule gitlinks are directories; their tracked children were
            # added to `tracked` recursively above.
            continue
        if path.is_symlink():
            omitted["symlink"] = omitted.get("symlink", 0) + 1
            continue
        try:
            size = path.stat().st_size
        except OSError:
            omitted["unreadable"] = omitted.get("unreadable", 0) + 1
            continue
        if size > MAX_DESCRIPTION_FILE_BYTES:
            omitted["oversized text summary"] = omitted.get("oversized text summary", 0) + 1
            continue
        try:
            raw = path.read_bytes()
            if b"\x00" in raw:
                omitted["binary file"] = omitted.get("binary file", 0) + 1
                continue
            content = raw.decode("utf-8")
        except (OSError, UnicodeError):
            omitted["binary or non-UTF-8 file"] = omitted.get("binary or non-UTF-8 file", 0) + 1
            continue
        if len(descriptions) >= MAX_DESCRIBED_FILES:
            omitted["inventory summary cap"] = omitted.get("inventory summary cap", 0) + 1
            continue
        descriptions.append(_describe_text_file(relative, content))

    tracked = sorted(set(tracked))
    top_level = sorted({item.split("/", 1)[0] for item in tracked})[:80]
    readme = _readme_summary(root, tracked)
    overview_parts = [
        f"Pinned GitHub repository {identity['owner_and_name']} at commit {identity['pinned_commit_sha']}.",
        f"The commit contains {len(tracked)} tracked paths; Stage E described {len(descriptions)} UTF-8 text files.",
    ]
    if top_level:
        overview_parts.append("Top-level files and directories: " + ", ".join(top_level) + ".")
    if readme:
        overview_parts.append("README introduction: " + readme)
    return {
        "repository": identity,
        "overview": " ".join(overview_parts),
        "tracked_file_count": len(tracked),
        "described_file_count": len(descriptions),
        "omitted_file_count": sum(omitted.values()),
        "omitted_by_reason": omitted,
        "description_policy": {
            "scope": "Git-tracked files only",
            "excluded_directories": sorted(SKIPPED_DIRECTORY_NAMES),
            "maximum_file_bytes": MAX_DESCRIPTION_FILE_BYTES,
            "maximum_described_files": MAX_DESCRIBED_FILES,
            "note": "Omitted files remain part of the pinned source tree; this inventory filters descriptions only.",
        },
        "files": descriptions,
    }


def run_stage_e(idea: dict[str, Any], output_dir: Path, baseline_config_path: Path | None = None) -> dict[str, Any]:
    """Clone a selected commit and create an evidence-based repository inventory.

    ``baseline_config_path`` remains accepted for old callers, but is intentionally
    unused: Stage E no longer runs repository commands or requires Docker.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    identity = _repo_identity(idea)
    report: dict[str, Any] = {
        "stage": "E",
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "repository_selection": idea.get("repository_selection"),
    }
    if identity is None:
        report.update({
            "status": "not_applicable", "passed": True,
            "summary": "The idea is self-contained and does not select a repository.",
            "repository_inventory": None,
        })
    else:
        try:
            with tempfile.TemporaryDirectory(prefix="taskforge-stage-e-") as temp_dir:
                checkout = Path(temp_dir) / "repository"
                clone_pinned_repository(identity, checkout)
                source_tree = repository_tree_manifest(checkout)
                if source_tree["symlink_count"] > 0:
                    raise RepositorySourceError(
                        f"Pinned repository {identity['owner_and_name']} contains "
                        f"{source_tree['symlink_count']} symlink(s). Stage H requires a "
                        "symlink-free workspace. Select a different repository."
                    )
                inventory = _inspect_repository(checkout, identity)
                inventory["source_tree"] = {
                    key: source_tree[key] for key in ("file_count", "symlink_count", "total_bytes", "tree_sha256")
                }
            inventory_path = output_dir / "repository-inventory.json"
            inventory_path.write_text(json.dumps(inventory, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            report.update({
                "status": "inspected", "passed": True,
                "summary": inventory["overview"],
                "repository_inventory": inventory,
                "repository_inventory_path": str(inventory_path.resolve()),
                "validation": "The pinned working tree fits the source cap and was inventoried; no build or baseline tests were run.",
            })
        except (RepositorySourceError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
            report.update({"status": "failed", "passed": False, "summary": str(exc)})

    (output_dir / "preflight.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return report
