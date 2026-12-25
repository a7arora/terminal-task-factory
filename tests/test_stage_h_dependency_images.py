import json
from pathlib import Path
from types import SimpleNamespace

from infra.stage_h_environment import prepare_authoring_image, task_authoring_profile
from infra.dependency_plan import parse_environment_plan
from stages.stage_h import package_verification


def make_plan():
    return {
        "authoring": {"dependencies": {
            "python": [{"package": "PyYAML", "version": "6.0.2", "imports": ["yaml"], "executables": []}],
            "os": [
                {"package": "iverilog", "version": "", "executables": ["iverilog", "vvp"]},
                {"package": "gcc-riscv64-unknown-elf", "version": "", "executables": ["riscv64-unknown-elf-gcc"]},
            ],
        }},
        "solver": {"dependencies": {
            "python": [],
            "os": [{"package": "iverilog", "version": "", "executables": ["iverilog", "vvp"]}],
        }},
    }


def test_authoring_image_installs_only_authoring_plan(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("unplanned-package\n")
    builds = []

    def build(command, **kwargs):
        context = Path(command[-1])
        builds.append(((context / "Dockerfile").read_text(), (context / "requirements.txt").read_text()))
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr("infra.stage_h_environment.subprocess.run", build)
    profile = task_authoring_profile({"owner_and_name": "example/repo"}, environment_plan=make_plan())
    tag = prepare_authoring_image(profile, tmp_path)
    assert tag.startswith("taskforge-stage-h-authoring:")
    dockerfile, requirements = builds[0]
    assert "iverilog" in dockerfile and "gcc-riscv64-unknown-elf" in dockerfile
    assert requirements.strip() == "PyYAML==6.0.2"
    assert "unplanned-package" not in requirements
    assert profile["required_imports"] == ["yaml"]
    assert "vvp" in profile["required_executables"]


def test_solver_image_uses_only_solver_packages(tmp_path, monkeypatch):
    calls = []
    image_id = "sha256:" + "a" * 64

    def process(argv, timeout):
        calls.append(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            stdout = image_id if "--format={{.Id}}" in argv else json.dumps([{"Id": image_id, "Size": 1}])
        else:
            stdout = ""
        return {"returncode": 0, "stdout": stdout, "stderr": ""}

    def wheels(package_dir, config, output_dir, inferred, **kwargs):
        assert inferred == []
        return {}

    monkeypatch.setattr(package_verification, "_run_process", process)
    monkeypatch.setattr(package_verification, "_acquire_wheels", wheels)
    plan = parse_environment_plan(make_plan())["solver"]
    config = {
        "base_image": "python:3.12-slim", "build_timeout_seconds": 30,
        "timeout_seconds": 30, "planned_solver_dependencies": plan,
    }
    package_verification._build_runtime_image(tmp_path, tmp_path / "build", config, "test", "12345678", 0, [])
    dockerfile = (tmp_path / "build/system-base/Dockerfile").read_text()
    assert "iverilog" in dockerfile
    assert "riscv" not in dockerfile and "PyYAML" not in dockerfile
    assert any(cmd[:2] == ["docker", "run"] for cmd in calls)
    assert config["docker_image"].startswith("taskforge/")
