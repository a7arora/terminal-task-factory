import json

import pytest

from infra.json_response import JSONResponseAmbiguityError, parse_json_object_response


def test_parses_strict_json_object():
    expected = {"decision": "approved", "nested": {"items": [1, 2]}}
    assert parse_json_object_response(json.dumps(expected)) == expected


@pytest.mark.parametrize(
    "response",
    [
        'Here is the result:\n{"decision":"approved","nested":{"items":[1,2]}}\nDone.',
        '```json\n{"decision":"approved","nested":{"items":[1,2]}}\n```',
        'Result: {"decision":"approved","note":"literal braces { } and \\\"quotes\\\""} (complete)',
    ],
)
def test_extracts_one_json_object_from_wrapped_response(response):
    result = parse_json_object_response(response)
    assert result["decision"] == "approved"


def test_rejects_multiple_standalone_json_values():
    response = 'Example: {"decision":"revise"}\nFinal: {"decision":"approved"}'
    with pytest.raises(JSONResponseAmbiguityError, match="2 standalone JSON values"):
        parse_json_object_response(response)


@pytest.mark.parametrize("response", ["Here is JSON: {\"unfinished\":", "", "   "])
def test_rejects_missing_or_truncated_json(response):
    with pytest.raises((ValueError, json.JSONDecodeError)):
        parse_json_object_response(response)


def test_rejects_non_object_json_response():
    with pytest.raises(ValueError, match="must contain a JSON object"):
        parse_json_object_response("[1, 2, 3]")
