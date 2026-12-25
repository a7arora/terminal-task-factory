"""Versioned task-design calibration prompts and strict report schemas."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import warnings
import yaml


CALIBRATION_ROOT = Path(__file__).resolve().parents[1] / "prompts" / "calibration"
DEFAULT_CALIBRATION_VERSION = "v1"
_DOMAIN_FILE = "verifier_patterns_by_domain.md"
_CHECK_TIERS = {"tier1_hard_fail", "tier2_refine"}
_TARGETS = {"instruction", "workspace", "tests", "trajectory", "manifest"}
CALIBRATION_CHECKS = {
    "rank_1_2_leakage": "tier1_hard_fail",
    "local_answer_oracle": "tier1_hard_fail",
    "hidden_rule_ambiguity": "tier1_hard_fail",
    "broken_baseline_workspace_mismatch": "tier1_hard_fail",
    "implementation_locked_grader": "tier1_hard_fail",
    "worksheet_voice": "tier2_refine",
    "shallow_depth": "tier2_refine",
    "busywork_sequence": "tier2_refine",
    "visible_only_fit": "tier2_refine",
}

# Stage A draws a category and subcategory from this vocabulary.
_DOMAIN_TO_HEADING = {
    "software/systems": "Systems / CLI / Services",
    "software/databases": "Systems / CLI / Services",
    "software/frontend": "Code Repair / Migrations / Applications",
    "software/algorithms": "Optimization / Geometry / Hardware",
    "software/data engineering": "ML / Statistics / Data Inference",
    "science": "Scientific / Numerical / Simulation",
    "science/chemistry": "Scientific / Numerical / Simulation",
    "science/biology": "Scientific / Numerical / Simulation",
    "science/math": "Scientific / Numerical / Simulation",
    "science/physics": "Scientific / Numerical / Simulation",
    "science/earth": "Scientific / Numerical / Simulation",
    "science/linguistics": "ML / Statistics / Data Inference",
    "science/robotics": "Scientific / Numerical / Simulation",
    "ml": "ML / Statistics / Data Inference",
    "operations/claims": "Scientific / Numerical / Simulation",
    "operations/logistics": "Optimization / Geometry / Hardware",
    "operations/compliance": "Scientific / Numerical / Simulation",
    "operations/finance": "Scientific / Numerical / Simulation",
    "operations/marketing": "ML / Statistics / Data Inference",
    "operations/supply chain": "Optimization / Geometry / Hardware",
    "security/cryptography": "ML / Statistics / Data Inference",
    "security/forensics": "Code Repair / Migrations / Applications",
    "security/appsec": "Code Repair / Migrations / Applications",
    "hardware/cad": "Optimization / Geometry / Hardware",
    "hardware/rtl": "Optimization / Geometry / Hardware",
    "media/design": "Optimization / Geometry / Hardware",
    "media/music": "ML / Statistics / Data Inference",
}
_CATEGORY_TO_HEADING = {
    "software": "Systems / CLI / Services",
    "science": "Scientific / Numerical / Simulation",
    "ml": "ML / Statistics / Data Inference",
    "operations": "Scientific / Numerical / Simulation",
    "security": "Code Repair / Migrations / Applications",
    "hardware": "Optimization / Geometry / Hardware",
    "media": "ML / Statistics / Data Inference",
}
_FALLBACK_HEADING = "Systems / CLI / Services"
_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "calibration.yaml"


def configured_calibration_version() -> str | None:
    value = yaml.safe_load(_CONFIG_PATH.read_text(encoding="utf-8"))
    version = value.get("calibration_version") if isinstance(value, dict) else None
    if version is not None and not isinstance(version, str):
        raise ValueError("calibration_version must be a string or null")
    return version


def inject_generator_playbook(prompt: str, version: str | None) -> str:
    if version is None:
        return prompt
    if version != DEFAULT_CALIBRATION_VERSION:
        raise ValueError(f"unsupported calibration version: {version!r}")
    return prompt.rstrip() + "\n\n" + load_generator_playbook()


def _calibration_dir(version: str = DEFAULT_CALIBRATION_VERSION) -> Path:
    if not re.fullmatch(r"v[1-9][0-9]*", version):
        raise ValueError(f"invalid calibration version: {version!r}")
    path = CALIBRATION_ROOT / version
    if not path.is_dir():
        raise FileNotFoundError(f"calibration prompt set not found: {path}")
    return path


def load_generator_playbook() -> str:
    return (_calibration_dir() / "generator_playbook.md").read_text(encoding="utf-8")


def load_judge_rubric() -> str:
    return (_calibration_dir() / "judge_rubric.md").read_text(encoding="utf-8")


def _sections(markdown: str) -> dict[str, str]:
    found = list(re.finditer(r"^## (.+?)\s*$", markdown, re.MULTILINE))
    result: dict[str, str] = {}
    for index, match in enumerate(found):
        end = found[index + 1].start() if index + 1 < len(found) else len(markdown)
        result[match.group(1).strip()] = markdown[match.end():end].strip()
    return result


def domain_verifier_heading(domain: str) -> str | None:
    """Map a Stage A category/subcategory or known verifier heading."""
    value = " ".join(domain.strip().casefold().split())
    headings = set(_sections((_calibration_dir() / _DOMAIN_FILE).read_text(encoding="utf-8")))
    if value in headings:
        return next(item for item in headings if item.casefold() == value)
    heading = _DOMAIN_TO_HEADING.get(value)
    if heading is None and "/" in value:
        heading = _DOMAIN_TO_HEADING.get(value.rsplit("/", 1)[-1])
    if heading is None:
        heading = _CATEGORY_TO_HEADING.get(value)
    return heading if heading in headings else None


def load_domain_verifier_slice(domain: str) -> str:
    markdown = (_calibration_dir() / _DOMAIN_FILE).read_text(encoding="utf-8")
    sections = _sections(markdown)
    heading = domain_verifier_heading(domain)
    if heading is None:
        warnings.warn(
            f"No domain verifier calibration for {domain!r}; using {_FALLBACK_HEADING!r}",
            RuntimeWarning,
            stacklevel=2,
        )
        heading = _FALLBACK_HEADING
    if heading not in sections:
        raise ValueError(f"calibration domain heading is missing: {heading}")
    return f"## {heading}\n\n{sections[heading]}"


def calibration_fingerprint() -> str:
    """Return the stable first ten hex digits over the versioned prompt set."""
    root = _calibration_dir()
    digest = hashlib.sha256()
    for name in ("generator_playbook.md", "judge_rubric.md", _DOMAIN_FILE):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update((root / name).read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()[:10]


def calibration_metadata(version: str | None) -> dict[str, str | None]:
    return {
        "calibration_version": version,
        "calibration_fingerprint": calibration_fingerprint() if version is not None else None,
    }


def _strict_string(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value


@dataclass(frozen=True)
class JudgeCheckResult:
    check_id: str
    tier: str
    passed: bool
    evidence: str
    target_artifact: str

    @classmethod
    def from_dict(cls, value: object) -> "JudgeCheckResult":
        fields = {"check_id", "tier", "passed", "evidence", "target_artifact"}
        if not isinstance(value, dict) or set(value) != fields:
            raise ValueError(f"JudgeCheckResult must contain exactly {sorted(fields)}")
        check_id = _strict_string(value["check_id"], "check_id")
        tier = value["tier"]
        passed = value["passed"]
        target = value["target_artifact"]
        if not isinstance(tier, str) or tier not in _CHECK_TIERS:
            raise ValueError(f"invalid judge check tier: {tier!r}")
        if not isinstance(passed, bool):
            raise ValueError("passed must be boolean")
        if not isinstance(target, str) or target not in _TARGETS:
            raise ValueError(f"invalid target_artifact: {target!r}")
        return cls(check_id, tier, passed, _strict_string(value["evidence"], "evidence"), target)

    def to_dict(self) -> dict[str, object]:
        return {
            "check_id": self.check_id, "tier": self.tier, "passed": self.passed,
            "evidence": self.evidence, "target_artifact": self.target_artifact,
        }


@dataclass(frozen=True)
class JudgeReport:
    summary: str
    checks: list[JudgeCheckResult]

    @classmethod
    def from_dict(cls, value: object) -> "JudgeReport":
        if not isinstance(value, dict) or set(value) != {"summary", "checks"}:
            raise ValueError("JudgeReport must contain exactly summary and checks")
        summary = _strict_string(value["summary"], "summary")
        raw = value["checks"]
        if not isinstance(raw, list) or not raw:
            raise ValueError("JudgeReport checks must be a non-empty array")
        checks = [JudgeCheckResult.from_dict(item) for item in raw]
        ids = [item.check_id for item in checks]
        if len(ids) != len(set(ids)):
            raise ValueError("JudgeReport check_id values must be unique")
        if set(ids) != set(CALIBRATION_CHECKS):
            raise ValueError("JudgeReport must contain exactly the nine calibrated check IDs")
        for check in checks:
            if check.tier != CALIBRATION_CHECKS[check.check_id]:
                raise ValueError(f"JudgeReport check {check.check_id!r} has the wrong tier")
        return cls(summary, checks)

    @classmethod
    def from_legacy(cls, value: dict[str, object]) -> "JudgeReport":
        """Build a structured calibration report from the Stage I legacy judgment."""
        raw_checks = value.get("calibration_checks")
        return cls.from_dict({"summary": str(value.get("summary") or "Task review"), "checks": raw_checks})

    @property
    def has_hard_fail(self) -> bool:
        return any(check.tier == "tier1_hard_fail" and not check.passed for check in self.checks)

    @property
    def tier2_failures(self) -> list[JudgeCheckResult]:
        return [check for check in self.checks if check.tier == "tier2_refine" and not check.passed]

    @property
    def failed_check_ids(self) -> list[str]:
        return [check.check_id for check in self.checks if not check.passed]

    def to_dict(self) -> dict[str, object]:
        return {"summary": self.summary, "checks": [item.to_dict() for item in self.checks]}
