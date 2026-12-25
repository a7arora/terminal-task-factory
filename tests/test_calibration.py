import re

import pytest

from infra.calibration import (
    CALIBRATION_CHECKS,
    JudgeReport,
    calibration_fingerprint,
    load_domain_verifier_slice,
)


def _judge_report(*, failed=()):
    return JudgeReport.from_dict({
        "summary": "review",
        "checks": [{
            "check_id": check_id,
            "tier": tier,
            "passed": check_id not in failed,
            "evidence": "checked evidence",
            "target_artifact": "trajectory" if check_id == "shallow_depth" else "instruction",
        } for check_id, tier in CALIBRATION_CHECKS.items()],
    })


def test_domain_verifier_loader_selects_subcategory_and_warns_on_unknown():
    exact = load_domain_verifier_slice("software/frontend")
    assert "Code Repair / Migrations / Applications" in exact
    assert "## Systems / CLI / Services" not in exact

    with pytest.warns(RuntimeWarning, match="No domain verifier calibration"):
        fallback = load_domain_verifier_slice("unknown/new-domain")
    assert "## Systems / CLI / Services" in fallback


def test_calibration_fingerprint_is_ten_hex_characters():
    assert re.fullmatch(r"[0-9a-f]{10}", calibration_fingerprint())


def test_judge_report_exposes_tier_failures_and_rejects_missing_checks():
    report = _judge_report(failed={"rank_1_2_leakage", "shallow_depth"})
    assert report.has_hard_fail
    assert [check.check_id for check in report.tier2_failures] == ["shallow_depth"]
    assert set(report.failed_check_ids) == {"rank_1_2_leakage", "shallow_depth"}
    with pytest.raises(ValueError, match="non-empty array"):
        JudgeReport.from_dict({"summary": "incomplete", "checks": []})


