from stages.stage_h.package_verification import _hash_tree


def test_hash_tree_can_exclude_ephemeral_files(tmp_path):
    for name in (".git/index", "pkg/__pycache__/module.pyc", "loose.pyc", "pkg/module.py"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("original")

    strict = _hash_tree(tmp_path)
    filtered = _hash_tree(tmp_path, exclude_ephemeral=True)
    for name in (".git/index", "pkg/__pycache__/module.pyc", "loose.pyc"):
        (tmp_path / name).write_text("changed")
    assert _hash_tree(tmp_path) != strict
    assert _hash_tree(tmp_path, exclude_ephemeral=True) == filtered

    (tmp_path / "pkg/module.py").write_text("changed")
    assert _hash_tree(tmp_path, exclude_ephemeral=True) != filtered
