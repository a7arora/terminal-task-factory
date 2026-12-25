from stages import stage_e


def test_stage_e_rejects_pinned_repository_with_symlink(tmp_path, monkeypatch):
    def fake_clone(identity, checkout):
        checkout.mkdir()
        (checkout / "source.py").write_text("pass\n", encoding="utf-8")
        (checkout / "alias.py").symlink_to("source.py")

    monkeypatch.setattr(stage_e, "clone_pinned_repository", fake_clone)
    idea = {
        "repository_selection": {
            "owner_and_name": "example/project",
            "url": "https://github.com/example/project",
            "pinned_commit_sha": "a" * 40,
        }
    }
    report = stage_e.run_stage_e(idea, tmp_path / "stage-e")
    assert report["passed"] is False
    assert report["status"] == "failed"
    assert "1 symlink(s)" in report["summary"]
    assert not (tmp_path / "stage-e" / "repository-inventory.json").exists()
