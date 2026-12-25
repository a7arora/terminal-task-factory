import pytest

from infra.benchmark_paper_reader import (
    PAPER_DOC_ID,
    PAPER_SECTIONS,
    PAPER_TITLE,
    PAPER_AGENT_INSTRUCTION,
    paper_tool_definition,
    read_benchmark_paper_section,
)


def test_paper_tool_uses_document_and_named_section_ids():
    definition = paper_tool_definition()
    assert definition["name"] == "read_benchmark_paper_section"
    assert definition["input_schema"]["required"] == ["doc_id", "section_id"]
    assert definition["input_schema"]["properties"]["doc_id"]["enum"] == [PAPER_DOC_ID]
    assert set(definition["input_schema"]["properties"]["section_id"]["enum"]) == set(PAPER_SECTIONS)


def test_system_index_summarizes_sections_and_explains_full_section_retrieval():
    assert all(f"`{section_id}` — " in PAPER_AGENT_INSTRUCTION for section_id in PAPER_SECTIONS)
    assert "one-sentence summary" in PAPER_AGENT_INSTRUCTION
    assert "complete named section" in PAPER_AGENT_INSTRUCTION


@pytest.mark.parametrize(
    ("doc_id", "section_id", "message"),
    [
        ("other", "sec_4_difficulty", "unknown document"),
        (PAPER_DOC_ID, "missing_section", "unknown section"),
    ],
)
def test_reader_rejects_unknown_document_or_section(monkeypatch, tmp_path, doc_id, section_id, message):
    from infra import benchmark_paper_reader as reader

    monkeypatch.setattr(reader, "PAPER_PATH", tmp_path / "paper.pdf")
    reader.PAPER_PATH.touch()
    with pytest.raises(ValueError, match=message):
        read_benchmark_paper_section(doc_id, section_id)


def test_reader_returns_full_section_text_without_neighboring_section(monkeypatch, tmp_path):
    from infra import benchmark_paper_reader as reader

    monkeypatch.setattr(reader, "PAPER_PATH", tmp_path / "paper.pdf")
    reader.PAPER_PATH.touch()
    monkeypatch.setattr(
        reader,
        "_extract_pages",
        lambda start, end: (
            8,
            [{
                "page": start,
                "text": (
                    "3.2 Over-Prescriptive Instructions\n"
                    "State the goal and let the agent discover the solution.\n"
                    "Keep the complete section context.\n"
                    "3.3 Clerical Difficulty\n"
                    "This belongs to the next section."
                ),
            }],
        ),
    )
    result = read_benchmark_paper_section(PAPER_DOC_ID, "sec_3_2_overprescriptive_instructions")
    assert result["title"] == PAPER_TITLE
    assert result["page_range"] == [3, 3]
    assert "Keep the complete section context." in result["text"]
    assert "3.3 Clerical Difficulty" not in result["text"]
