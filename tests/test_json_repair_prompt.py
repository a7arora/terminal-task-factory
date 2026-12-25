import json

import pytest

from infra.json_repair_agent import JSON_ONLY_INSTRUCTION, _normalize_repair_output, _repair_prompt
from infra.json_response import JSONResponseAmbiguityError


def test_json_repair_prompt_repeats_json_only_instruction_at_both_ends():
    prompt = _repair_prompt("Stage B", "original request", "invalid JSON", "parse error")

    assert prompt.startswith(JSON_ONLY_INSTRUCTION + "\n\n")
    assert prompt.endswith("\n\n" + JSON_ONLY_INSTRUCTION)


def test_stage_i_judge_repair_prompt_requires_structured_nonempty_evidence():
    prompt = _repair_prompt("Stage I judge", "original request", "invalid JSON", "evidence must be an array")

    assert "non-empty JSON array of objects" in prompt
    assert "`source`" in prompt and "`reference`" in prompt and "`quote_or_value`" in prompt
    assert "do not invent citations" in prompt


def test_other_repair_prompts_do_not_receive_stage_i_schema_rules():
    prompt = _repair_prompt("Stage F", "original request", "invalid JSON", "schema error")

    assert "Stage I judge finding schema requirement" not in prompt


def test_repair_output_is_normalized_before_stage_validation():
    repaired = '{"decision":"approved"}\n\n examiner note: cleanup complete'

    normalized = _normalize_repair_output("Stage G", repaired)

    assert json.loads(normalized) == {"decision": "approved"}


def test_repair_output_normalization_rejects_multiple_json_objects():
    repaired = '{"decision":"revise"}\n{"decision":"approved"}'

    with pytest.raises(JSONResponseAmbiguityError):
        _normalize_repair_output("Stage G", repaired)
