"""Provision and check optional repository-specific Stage H authoring images."""
from __future__ import annotations

import hashlib
import json
import re
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import yaml
from infra.dependency_plan import parse_environment_plan

CONFIG = Path(__file__).resolve().parents[1] / "config" / "stage_h_environments.yaml"
DEFAULT_IMAGE = "python:3.12-slim"


def authoring_profile(repository: dict[str, Any] | None) -> dict[str, Any]:
    if not repository:
        return {}
    profiles = yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}
    return dict((profiles.get("repositories") or {}).get(repository.get("owner_and_name"), {}))


def task_authoring_profile(repository: dict[str, Any] | None, history_plan: dict | None = None,
                           environment_plan: dict | None = None) -> dict:
    """Add the authoring tools needed before a synthetic history exists."""
    profile = authoring_profile(repository) if environment_plan is None else {}
    if history_plan is not None:
        profile["system_packages"] = list(dict.fromkeys([*profile.get("system_packages", []), "git"]))
        profile["required_executables"] = list(dict.fromkeys([*profile.get("required_executables", []), "git"]))
        profile["build_image"] = True
        if repository is not None:
            profile["include_git_history"] = True
    if environment_plan is not None:
        deps = parse_environment_plan(environment_plan)["authoring"]
        profile["system_packages"] = sorted(set(profile.get("system_packages", []) + deps["apt"]))
        profile["required_executables"] = sorted(set(profile.get("required_executables", []) + deps["executables"]))
        profile["required_imports"] = sorted(set(profile.get("required_imports", []) + deps["imports"]))
        profile["planned_python_packages"] = deps["pip"]
        profile["use_repository_requirements"] = False
        profile["build_image"] = True
    return profile


def prepare_authoring_image(profile: dict[str, Any], repository: Path | None, *,
                            base_image: str = DEFAULT_IMAGE,
                            image_namespace: str = "taskforge-stage-h-authoring") -> str:
    """Build a reusable authoring image from a pinned checkout when requested."""
    has_requirements = repository is not None and (repository / "requirements.txt").is_file()
    if not profile.get("build_image") and not has_requirements and not profile.get("include_git_history"):
        return DEFAULT_IMAGE
    if repository is None and (profile.get("include_git_history") or profile.get("requirements_file")):
        raise ValueError("Stage H repository profile requires a repository")
    relative = Path(profile.get("requirements_file", "requirements.txt"))
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("requirements_file must be repository-relative")
    use_requirements = profile.get("use_repository_requirements", True)
    requirements = (repository / relative).read_bytes() if use_requirements and repository and (repository / relative).is_file() else b""
    planned = profile.get("planned_python_packages", [])
    if planned:
        requirements += ("\n" + "\n".join(planned) + "\n").encode()
    packages = list(profile.get("system_packages", []))
    if profile.get("include_git_history") and "git" not in packages:
        packages.append("git")
    if not isinstance(packages, list) or any(
        not isinstance(p, str) or not re.fullmatch(r"[a-z0-9][a-z0-9.+-]*(?:=[A-Za-z0-9][A-Za-z0-9.+:~_-]*)?", p) for p in packages
    ):
        raise ValueError("invalid Stage H system package name")
    dockerfile = (
        f"FROM {base_image}\n"
        + (f"RUN apt-get update && apt-get install -y --no-install-recommends {' '.join(packages)} && rm -rf /var/lib/apt/lists/*\n" if packages else "")
        + "COPY requirements.txt /tmp/requirements.txt\n"
        + "RUN pip install --no-cache-dir -r /tmp/requirements.txt\n"
    )
    digest = hashlib.sha256(dockerfile.encode() + b"\0" + requirements).hexdigest()[:24]
    tag = f"{image_namespace}:{digest}"
    with tempfile.TemporaryDirectory(prefix="taskforge-authoring-image-") as directory:
        context = Path(directory)
        (context / "Dockerfile").write_text(dockerfile, encoding="utf-8")
        (context / "requirements.txt").write_bytes(requirements)
        result = subprocess.run(
            ["docker", "build", "--tag", tag, str(context)],
            text=True, capture_output=True, timeout=3600, check=False,
        )
        if result.returncode:
            raise RuntimeError(f"Stage H authoring image build failed: {result.stderr[-4000:]}")
    return tag


def repository_requirements(repository: Path | None) -> list[str]:
    """Return direct pip requirements for runtime wheel resolution."""
    if repository is None or not (repository / "requirements.txt").is_file():
        return []
    lines = (repository / "requirements.txt").read_text(encoding="utf-8").splitlines()
    requirements = [line.split(" #", 1)[0].strip() for line in lines]
    requirements = [line for line in requirements if line and not line.startswith("#")]
    if any(line.startswith("-") or "\\n" in line for line in requirements):
        raise ValueError("repository requirements.txt must contain package requirements; nested files and pip options need an explicit profile")
    return requirements


def check_authoring_capabilities(sandbox: Any, profile: dict[str, Any]) -> dict[str, Any]:
    """Check configured imports and executables in the actual authoring image."""
    imports = profile.get("required_imports", [])
    executables = list(profile.get("required_executables", []))
    distributions = profile.get("planned_python_packages", [])
    packages = [p.split("=", 1)[0] for p in profile.get("system_packages", [])]
    if profile.get("include_git_history") and "git" not in executables:
        executables.append("git")
    if not imports and not executables and not distributions and not packages and not profile.get("include_git_history"):
        return {"status": "not_requested"}
    code = (
        "import importlib, importlib.metadata, json, pathlib, shutil, subprocess; "
        f"modules={imports!r}; executables={executables!r}; distributions={distributions!r}; packages={packages!r}; "
        "[importlib.import_module(m) for m in modules]; "
        "assert all(importlib.metadata.version(d.split('==')[0]) == d.split('==')[1] for d in distributions), 'Python distribution version mismatch'; "
        "missing=[e for e in executables if not shutil.which(e)]; "
        "assert not missing, f'missing executables: {missing}'; "
        + ("assert pathlib.Path('/workspace/workspace/repository/.git').is_dir(), 'missing repository history'; "
           if profile.get("include_git_history") else "")
        + "print(json.dumps({'installed_os_packages': subprocess.check_output(['dpkg-query', '-W', '-f=${Package}=${Version}\\n', *packages], text=True).splitlines() if packages else []}))"
    )
    result = sandbox.execute("python -c " + shlex.quote(code), 120)
    if result.get("returncode") != 0:
        raise RuntimeError(f"Stage H authoring capability check failed: {result.get('stderr', '')[-3000:]}")
    installed = json.loads(result["stdout"].strip().splitlines()[-1])["installed_os_packages"]
    return {"status": "passed", "required_imports": imports, "required_executables": executables,
            "required_distributions": distributions,
            "installed_os_packages": installed,
            "git_history_required": bool(profile.get("include_git_history"))}
