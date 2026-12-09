from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from infra.repository_source import (
    RepositorySourceError,
    RepositorySourceLimitError,
    copy_repository_worktree,
    repository_tree_manifest,
    stage_e_repository_source,
)
from stages import stage_e
from stages.stage_h._generation_common import MAX_FILE_BYTES, MAX_PACKAGE_BYTES


def test_stage_e_reports_deterministic_descriptions_for_eligible_files(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "vendor").mkdir()
    (root / "assets").mkdir()
    (root / "README.md").write_text("# Example\n\nA useful project description.\n", encoding="utf-8")
    (root / "pkg" / "mod.py").write_text('"""Module summary."""\n\nclass Client:\n    pass\n', encoding="utf-8")
    (root / "tests" / "test_mod.py").write_text("def test_client():\n    pass\n", encoding="utf-8")
    (root / "vendor" / "lib.py").write_text("class Vendored:\n    pass\n", encoding="utf-8")
    (root / "assets" / "data.bin").write_bytes(b"\x00\x01\x02")
    tracked = b"README.md\x00assets/data.bin\x00pkg/mod.py\x00tests/test_mod.py\x00vendor/lib.py\x00"

    def fake_run(args, **kwargs):
        assert args[-2:] == ["ls-files", "-z"]
        return SimpleNamespace(returncode=0, stdout=tracked, stderr=b"")

    monkeypatch.setattr(stage_e.subprocess, "run", fake_run)
    inventory = stage_e._inspect_repository(
        root,
        {
            "url": "https://github.com/example/project",
            "owner_and_name": "example/project",
            "pinned_commit_sha": "a" * 40,
        },
    )

    assert [item["path"] for item in inventory["files"]] == [
        "README.md", "pkg/mod.py", "tests/test_mod.py",
    ]
    assert inventory["files"][1]["language"] == "Python"
    assert "Module summary" in inventory["files"][1]["description"]
    assert "Client" in inventory["files"][1]["description"]
    assert inventory["files"][2]["description"].startswith("test source;")
    assert inventory["omitted_by_reason"]["generated, vendored, or environment directory"] == 1
    assert inventory["omitted_by_reason"]["binary file"] == 1
    assert "A useful project description" in inventory["overview"]


def test_stage_e_without_repository_writes_not_applicable_report(tmp_path):
    report = stage_e.run_stage_e({"repository_selection": None}, tmp_path)

    assert report["status"] == "not_applicable"
    assert report["passed"] is True
    assert report["repository_inventory"] is None
    assert (tmp_path / "preflight.json").is_file()


def test_source_manifest_enforces_per_file_and_aggregate_limits(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "large.bin").write_bytes(b"x" * 11)
    with pytest.raises(RepositorySourceLimitError, match="repository file exceeds"):
        repository_tree_manifest(root, max_file_bytes=10)

    (root / "large.bin").unlink()
    (root / "one").write_bytes(b"123456")
    (root / "two").write_bytes(b"abcdef")
    with pytest.raises(RepositorySourceLimitError, match="working tree exceeds"):
        repository_tree_manifest(root, max_total_bytes=10)


def test_source_manifest_allows_internal_symlinks_and_rejects_escaping_links(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "target.txt").write_text("source", encoding="utf-8")
    (root / "alias.txt").symlink_to("target.txt")
    manifest = repository_tree_manifest(root)
    assert manifest["symlink_count"] == 1

    (root / "alias.txt").unlink()
    (root / "escape.txt").symlink_to("../outside.txt")
    with pytest.raises(RepositorySourceError, match="escapes"):
        repository_tree_manifest(root)


def test_copy_repository_worktree_keeps_source_files_and_safe_links_but_omits_git(tmp_path):
    source = tmp_path / "checkout"
    source.mkdir()
    (source / ".git").mkdir()
    (source / ".git" / "config").write_text("private metadata", encoding="utf-8")
    (source / "data.bin").write_bytes(b"\x00\xffsource")
    (source / "alias").symlink_to("data.bin")
    destination = tmp_path / "package" / "repository"

    copy_repository_worktree(source, destination)

    assert not (destination / ".git").exists()
    assert (destination / "data.bin").read_bytes() == b"\x00\xffsource"
    assert (destination / "alias").is_symlink()
    assert repository_tree_manifest(destination)["symlink_count"] == 1


def test_stage_e_source_report_must_match_selected_pin():
    selection = {
        "url": "https://github.com/example/project",
        "owner_and_name": "example/project",
        "pinned_commit_sha": "a" * 40,
    }
    report = {
        "status": "inspected",
        "passed": True,
        "repository_selection": selection,
        "repository_inventory": {
            "repository": dict(selection),
            "source_tree": {"file_count": 2, "symlink_count": 0, "total_bytes": 12, "tree_sha256": "b" * 64},
        },
    }
    assert stage_e_repository_source(report)["pinned_commit_sha"] == "a" * 40
    report["repository_inventory"]["repository"]["pinned_commit_sha"] = "c" * 40
    with pytest.raises(RepositorySourceError, match="does not match"):
        stage_e_repository_source(report)


def test_stage_h_package_caps_are_raised():
    assert MAX_FILE_BYTES == 16 * 1024 * 1024
    assert MAX_PACKAGE_BYTES == 100 * 1024 * 1024
