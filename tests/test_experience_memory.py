import json

import pytest

from memory.experience_memory import (
    canonical_card, get_card, list_card_previews, persist_card, public_card_context,
    search_cards, validate_card, validate_lessons,
)


def sample_lessons():
    return [
        "Verify submission paths with a real grading cycle.",
        "Compute expected outputs independently.",
        "Test plausible near-misses with negative controls.",
        "Measure difficulty after fairness repairs.",
        "Check examples for unintended answer clues.",
    ]


def test_compact_card_round_trip(tmp_path):
    card = canonical_card(
        {"lessons": sample_lessons()}, run_id="run-1", task_id="task-1",
        task_title="Example", outcome="accepted", difficulty="moderate",
        category="Software", subcategory="Algorithms",
    )
    path = tmp_path / "cards.jsonl"
    assert persist_card(path, card)[1]
    assert not persist_card(path, card)[1]
    assert get_card(path, card["card_id"]) == card
    assert search_cards(path, query="negative controls")[0] == card
    assert list_card_previews(path)["cards"][0]["lesson_preview"] == card["lessons"][0]
    context = public_card_context([card])
    assert card["lessons"][0] in context
    assert card["card_id"] not in context
    assert "source_run_id" not in context
    assert json.loads(path.read_text())["schema_version"] == 2


@pytest.mark.parametrize("lessons", [
    [], ["One."] * 5, sample_lessons()[:4],
    ["One. Two. Three."] + sample_lessons()[1:],
    ["Line one\nLine two"] + sample_lessons()[1:],
    sample_lessons() * 5,
])
def test_reject_invalid_lessons(lessons):
    with pytest.raises(ValueError):
        validate_lessons(lessons)


def test_reject_extra_proposal_fields():
    with pytest.raises(ValueError):
        canonical_card(
            {"lessons": sample_lessons(), "summary": "Extra"},
            run_id="run", task_id="task", task_title="Title", outcome="accepted",
            difficulty=None, category=None, subcategory=None,
        )
