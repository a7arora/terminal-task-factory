from dataclasses import asdict

import pytest

from infra.json_validation import JSONResponseValidationError, validate_response_schema, validate_checks
from stages.response_schemas import B_RESPONSE, G_RESPONSE, H_RESPONSE, I_REPAIR, J_RESPONSE


def test_collects_nested_and_sibling_errors():
    response = {
        "decision": "approved",
        "findings": [{"severity": "bogus", "location": [], "thoughts": "x"},
                     {"severity": "minor", "location": "x", "issue": "", "action": "fix"}],
        "edits": "none",
        "blockers": [],
    }
    with pytest.raises(JSONResponseValidationError) as exc:
        validate_response_schema(response, G_RESPONSE)
    issues = {item.path: item for item in exc.value.issues}
    assert issues["$.blockers"].code == "extra_field"
    assert issues["$.findings[0].issue"].code == "missing_field"
    assert issues["$.findings[0].thoughts"].code == "extra_field"
    assert asdict(issues["$.findings[0].location"])["actual"] == "array"
    assert issues["$.findings[1].issue"].code == "empty"
    assert issues["$.edits"].expected == "array"


@pytest.mark.parametrize("schema", [B_RESPONSE, G_RESPONSE, H_RESPONSE, I_REPAIR, J_RESPONSE])
def test_each_agent_contract_collects_missing_fields(schema):
    with pytest.raises(JSONResponseValidationError) as exc:
        validate_response_schema({"unexpected": True}, schema)
    assert len(exc.value.issues) >= 2


def test_independent_semantic_checks_are_collected():
    def fail(message):
        raise ValueError(message)

    with pytest.raises(JSONResponseValidationError) as exc:
        validate_checks([("$.a", lambda: fail("first")), ("$.b", lambda: fail("second"))])
    assert [item.path for item in exc.value.issues] == ["$.a", "$.b"]
