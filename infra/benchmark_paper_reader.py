"""Section index and bounded-by-section access to the benchmark design paper."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any


PAPER_TITLE = (
    "What Makes a Good Terminal-Agent Benchmark Task: A Guideline for "
    "Adversarial, Difficult, and Legible Evaluation Design"
)
PAPER_DOC_ID = "terminal_agent_benchmark"
PAPER_PATH = Path(__file__).resolve().parents[1] / "references" / "What Makes a Good Terminal-Agent Benchmark Task.pdf"
SWIFT_READER_PATH = Path(__file__).with_name("read_pdf_pages.swift")

# Page bounds are internal extraction hints. The reader returns the complete named section.
PAPER_SECTIONS: dict[str, dict[str, Any]] = {
    "abstract": {"title": "Abstract", "start": "Abstract", "end": "1 Introduction", "pages": (1, 1),
                 "summary": "The abstract frames benchmark authoring as evaluation design and lists common ways prompt-like instructions and weak verification undermine tasks."},
    "sec_1_introduction": {"title": "1 Introduction", "start": "1 Introduction", "end": "2 Benchmarks Should Be Adversarial, Difficult, and Legible", "pages": (1, 2),
                            "summary": "The introduction contrasts prompts that help agents succeed with benchmarks that should reveal whether they can solve the problem."},
    "sec_2_adversarial_difficult_legible": {"title": "2 Benchmarks Should Be Adversarial, Difficult, and Legible", "start": "2 Benchmarks Should Be Adversarial, Difficult, and Legible", "end": "3 A Taxonomy of Bad Tasks", "pages": (2, 3),
                                              "summary": "This section describes the balance between a clear, verifiable objective, meaningful challenge, realistic context, and practical execution costs."},
    "sec_3_taxonomy": {"title": "3 A Taxonomy of Bad Tasks", "start": "3 A Taxonomy of Bad Tasks", "end": "4 What Difficulty Actually Means", "pages": (3, 5),
                        "summary": "The taxonomy groups instruction, oracle, testing, and environment failures that make tasks unfair, shallow, or easy to game."},
    "sec_3_1_ai_generated_instructions": {"title": "3.1 AI-Generated Instructions", "start": "3.1 AI-Generated Instructions", "end": "3.2 Over-Prescriptive Instructions", "pages": (3, 3),
                                           "summary": "This subsection warns that generic, verbose, over-structured instructions can read like prompts optimized to help the solver rather than evaluate it."},
    "sec_3_2_overprescriptive_instructions": {"title": "3.2 Over-Prescriptive Instructions", "start": "3.2 Over-Prescriptive Instructions", "end": "3.3 Clerical Difficulty", "pages": (3, 3),
                                              "summary": "This subsection argues that instructions should state a clear outcome without prescribing the diagnosis or solution steps."},
    "sec_3_3_clerical_difficulty": {"title": "3.3 Clerical Difficulty", "start": "3.3 Clerical Difficulty", "end": "3.4 Solutions That Assume Hidden Knowledge", "pages": (3, 4),
                                     "summary": "This subsection distinguishes substantive problem-solving from failures caused mainly by formatting, administrative details, or too many small deliverables."},
    "sec_3_4_hidden_knowledge": {"title": "3.4 Solutions That Assume Hidden Knowledge", "start": "3.4 Solutions That Assume Hidden Knowledge", "end": "3.5 Tests That Validate the Wrong Things", "pages": (4, 4),
                                 "summary": "This subsection says oracle solutions should discover the needed facts through the environment instead of relying on author-only knowledge."},
    "sec_3_5_tests_wrong_things": {"title": "3.5 Tests That Validate the Wrong Things", "start": "3.5 Tests That Validate the Wrong Things", "end": "3.6 Reward Hacking and Environment Leakage", "pages": (4, 4),
                                   "summary": "This subsection recommends outcome-focused tests that allow valid implementations and cover cases beyond the obvious example."},
    "sec_3_6_reward_hacking_environment_leakage": {"title": "3.6 Reward Hacking and Environment Leakage", "start": "3.6 Reward Hacking and Environment Leakage", "end": "4 What Difficulty Actually Means", "pages": (4, 5),
                                                    "summary": "This subsection focuses on preventing access to hidden answers and testing whether shortcuts or environment manipulation can earn reward."},
    "sec_4_difficulty": {"title": "4 What Difficulty Actually Means", "start": "4 What Difficulty Actually Means", "end": "5 Building Tasks That Work", "pages": (5, 6),
                          "summary": "This section defines useful difficulty as conceptual reasoning and debugging, recommends measuring it with capable agents, and rejects size or resource pressure as substitutes."},
    "sec_5_building_tasks": {"title": "5 Building Tasks That Work", "start": "5 Building Tasks That Work", "end": "6 Why This Matters", "pages": (6, 7),
                             "summary": "This section recommends running the oracle, inspecting agent failures, validating fairness, and grading outcomes rather than prescribed workflows."},
    "sec_6_why_this_matters": {"title": "6 Why This Matters", "start": "6 Why This Matters", "end": "Acknowledgments", "pages": (6, 7),
                                "summary": "The closing section argues that strong benchmarks should come from authentic engineering problems and verify results in language practitioners recognize."},
    "acknowledgments": {"title": "Acknowledgments", "start": "Acknowledgments", "end": "References", "pages": (7, 7),
                         "summary": "The acknowledgments credit the Terminal-Bench community and reviewers who contributed feedback."},
    "references": {"title": "References", "start": "References", "end": None, "pages": (7, 8),
                   "summary": "The references list related work on reward hacking, agent benchmarks, AI productivity, and specification gaming."},
}

PAPER_ROUTING_INDEX = "\n".join(
    f"- `{section_id}` — {section['summary']}"
    for section_id, section in PAPER_SECTIONS.items()
)
PAPER_AGENT_INSTRUCTION = (
    f"The optional local reference `{PAPER_DOC_ID}` is the paper {PAPER_TITLE!r}. "
    "The index below gives a one-sentence summary of each section; these are summaries, "
    "not the full paper. When you want the full context, call `read_benchmark_paper_section` "
    "with the document ID and any section ID shown below. The tool returns the complete named "
    "section. Read only sections relevant to your work and apply their ideas critically to the "
    "current task evidence; the paper is guidance, not a binding rubric or substitute for validation. "
    "Do not copy its prose into task materials.\n\n"
    "## Benchmark Design Paper Index\n" + PAPER_ROUTING_INDEX
)


def paper_tool_definition() -> dict[str, Any]:
    return {
        "name": "read_benchmark_paper_section",
        "description": (
            "Read the complete text of one named section from the local terminal-agent benchmark "
            "design paper. Available document and section IDs are in the benchmark design index."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "doc_id": {"type": "string", "enum": [PAPER_DOC_ID]},
                "section_id": {"type": "string", "enum": list(PAPER_SECTIONS)},
            },
            "required": ["doc_id", "section_id"],
            "additionalProperties": False,
        },
    }


def _extract_pages(start: int, end: int) -> tuple[int, list[dict[str, Any]]]:
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]

        reader = PdfReader(str(PAPER_PATH))
        if end > len(reader.pages):
            raise ValueError(f"section page range exceeds the PDF's {len(reader.pages)} pages")
        pages = [
            {"page": number, "text": reader.pages[number - 1].extract_text() or ""}
            for number in range(start, end + 1)
        ]
        return len(reader.pages), pages
    except ImportError:
        pass

    swift = shutil.which("swift")
    if swift is None or not SWIFT_READER_PATH.is_file():
        raise RuntimeError("PDF text extraction requires pypdf or Swift PDFKit on macOS")
    cache_dir = Path(tempfile.gettempdir()) / "taskforge-swift-module-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    completed = subprocess.run(
        [swift, "-module-cache-path", str(cache_dir), str(SWIFT_READER_PATH),
         str(PAPER_PATH), str(start), str(end)],
        check=False, capture_output=True, text=True, timeout=45,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"PDFKit page extraction failed: {completed.stderr[-2000:]}")
    payload = json.loads(completed.stdout)
    return int(payload["page_count"]), payload["pages"]


def _heading_pattern(title: str) -> re.Pattern[str]:
    flexible = r"\s+".join(re.escape(part) for part in title.split())
    return re.compile(rf"(?m)^\s*{flexible}\s*$")


def read_benchmark_paper_section(doc_id: str, section_id: str) -> dict[str, Any]:
    """Return the complete selected section; section size is bounded by this 8-page PDF."""
    if doc_id != PAPER_DOC_ID:
        raise ValueError(f"unknown document ID: {doc_id!r}")
    if section_id not in PAPER_SECTIONS:
        raise ValueError(f"unknown section ID: {section_id!r}")
    if not PAPER_PATH.is_file():
        raise FileNotFoundError(f"benchmark paper PDF is missing: {PAPER_PATH}")

    section = PAPER_SECTIONS[section_id]
    page_start, page_end = section["pages"]
    page_count, pages = _extract_pages(page_start, page_end)
    whole_text = "\n".join(str(page.get("text", "")) for page in pages)
    start_match = _heading_pattern(section["start"]).search(whole_text)
    if start_match is None:
        raise ValueError(f"could not locate section heading in extracted PDF text: {section['title']}")
    end_title = section.get("end")
    if end_title is None:
        section_text = whole_text[start_match.start():].strip()
    else:
        end_match = _heading_pattern(end_title).search(whole_text, start_match.end())
        if end_match is None:
            raise ValueError(f"could not locate end of section in extracted PDF text: {section['title']}")
        section_text = whole_text[start_match.start():end_match.start()].strip()
    return {
        "doc_id": PAPER_DOC_ID,
        "title": PAPER_TITLE,
        "section_id": section_id,
        "section_title": section["title"],
        "page_range": [page_start, page_end],
        "pdf_page_count": page_count,
        "text": section_text,
    }
