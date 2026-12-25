from pathlib import Path
from types import SimpleNamespace

from infra.repository_source import copy_repository_worktree
from infra.stage_h_environment import (
    DEFAULT_IMAGE,
    prepare_authoring_image,
    repository_requirements,
)


def test_repository_requirements_trigger_image_build_without_profile(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("numpy\n# comment\nfastapi\n")
    builds = []

    def build(command, **kwargs):
        context = Path(command[-1])
        builds.append(((context / "Dockerfile").read_text(), (context / "requirements.txt").read_text()))
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr("infra.stage_h_environment.subprocess.run", build)
    image = prepare_authoring_image({}, tmp_path)
    assert image.startswith("taskforge-stage-h-authoring:")
    assert "pip install" in builds[0][0]
    assert "apt-get install" not in builds[0][0]
    assert repository_requirements(tmp_path) == ["numpy", "fastapi"]


def test_history_profile_installs_git_and_preserves_metadata(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "requirements.txt").write_text("numpy\n")
    (source / ".git").mkdir()
    (source / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    dockerfiles = []

    def build(command, **kwargs):
        dockerfiles.append((Path(command[-1]) / "Dockerfile").read_text())
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr("infra.stage_h_environment.subprocess.run", build)
    prepare_authoring_image({"include_git_history": True}, source)
    assert "install -y --no-install-recommends git" in dockerfiles[0]
    copy_repository_worktree(source, tmp_path / "with-history", include_history=True)
    copy_repository_worktree(source, tmp_path / "snapshot")
    assert (tmp_path / "with-history" / ".git" / "HEAD").is_file()
    assert not (tmp_path / "snapshot" / ".git").exists()


def test_no_repository_dependencies_uses_default_image(tmp_path):
    assert prepare_authoring_image({}, tmp_path) == DEFAULT_IMAGE
    assert repository_requirements(tmp_path) == []
