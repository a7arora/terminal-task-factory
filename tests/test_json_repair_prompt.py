from infra.json_repair_agent import JSON_ONLY_INSTRUCTION, _repair_prompt


def test_json_repair_prompt_repeats_json_only_instruction_at_both_ends():
    prompt = _repair_prompt("Stage B", "original request", "invalid JSON", "parse error")

    assert prompt.startswith(JSON_ONLY_INSTRUCTION + "\n\n")
    assert prompt.endswith("\n\n" + JSON_ONLY_INSTRUCTION)
