import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from stages.stage_b import _validate_idea, _validate_response


PROMPT = Path(__file__).resolve().parents[1] / "prompts/stage_b_task_idea_generator.md"


def test_complete_prompt_example_matches_stage_b_contract():
    text = PROMPT.read_text(encoding="utf-8").split("### Complete response shape", 1)[1]
    match = re.search(r"```json\n(.*?)\n```", text, re.S)
    assert match
    response = json.loads(match.group(1))
    _validate_response(response)
    idea = response["idea"]
    topic = SimpleNamespace(category=idea["category"], subcategory=idea["subcategory"])
    _validate_idea(idea, topic, None, [], [])


def test_repository_example_has_expected_fields():
    from stages.stage_b import REPOSITORY_FIELDS

    text = PROMPT.read_text(encoding="utf-8").split("If you select a repository", 1)[1]
    example = json.loads(re.search(r"```json\n(.*?)\n```", text, re.S).group(1))
    assert set(example) == set(REPOSITORY_FIELDS)


@pytest.mark.parametrize("response", [
    {"idea": {}},
    {"idea": {}, "repository_decision_rationale": ""},
    {"idea": {}, "repository_decision_rationale": "reason", "dependency_graph": {}},
])
def test_invalid_response_envelope_rejected(response):
    with pytest.raises(ValueError):
        _validate_response(response)
