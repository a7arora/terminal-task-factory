"""Shared, append-only experience-card memory for benchmark construction."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_EXPERIENCE_MEMORY = Path(__file__).resolve().parent / "experience_cards.jsonl"
CARD_SCHEMA_VERSION = 2


def memory_path(path: str | Path | None = None) -> Path:
    raw = path or os.environ.get("TASKFORGE_EXPERIENCE_MEMORY")
    return Path(raw).expanduser().resolve() if raw else DEFAULT_EXPERIENCE_MEMORY.resolve()


def _read_cards(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    cards: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_SH)
        for line_number, raw in enumerate(stream, 1):
            if not raw.strip():
                continue
            try:
                card = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid experience-card JSON at {path}:{line_number}: {exc}") from exc
            card = compact_legacy_card(card)
            validate_card(card)
            cards.append(card)
    return cards


def validate_lessons(lessons: Any) -> None:
    """Validate the single list of transferable advice returned by Stage J."""
    if not isinstance(lessons, list) or not 5 <= len(lessons) <= 20:
        raise ValueError("experience lessons must contain 5–20 bullets")
    for lesson in lessons:
        if not isinstance(lesson, str) or not lesson.strip() or "\n" in lesson:
            raise ValueError("each experience lesson must be a non-empty single-line string")
        # Sentence endings followed by whitespace or end of string.
        if len(re.findall(r"[.!?]+(?=\s|$)", lesson.strip())) > 2:
            raise ValueError("each experience lesson may contain at most two sentences")
    if len({lesson.strip().casefold() for lesson in lessons}) != len(lessons):
        raise ValueError("experience lessons must be distinct")


def validate_card(card: Any) -> None:
    if not isinstance(card, dict):
        raise ValueError("experience card must be an object")
    required = {"schema_version", "card_id", "created_at_utc", "source_run_id",
                "source_task_id", "task_title", "scope", "lessons"}
    if set(card) != required or card["schema_version"] != CARD_SCHEMA_VERSION:
        raise ValueError("experience card must use the compact version 2 schema")
    for key in ("card_id", "created_at_utc", "source_run_id", "source_task_id", "task_title"):
        if not isinstance(card[key], str) or not card[key].strip():
            raise ValueError(f"experience card {key} must be non-empty text")
    scope = card["scope"]
    if not isinstance(scope, dict) or set(scope) != {"category", "subcategory", "behaviors"}:
        raise ValueError("experience card scope has an invalid shape")
    if any(scope[k] is not None and not isinstance(scope[k], str) for k in ("category", "subcategory")):
        raise ValueError("experience card category and subcategory must be text or null")
    if not isinstance(scope["behaviors"], list) or any(not isinstance(x, str) for x in scope["behaviors"]):
        raise ValueError("experience card behaviors must be an array of strings")
    validate_lessons(card["lessons"])


def compact_legacy_card(card: dict[str, Any]) -> dict[str, Any]:
    """Project a v1 card into compact advice for existing memory files."""
    if card.get("schema_version") != 1:
        return card
    lessons = []
    seen = set()
    groups = [card.get(k, []) for k in ("selection_guidance", "generation_guidance",
                                        "useful_design_patterns", "anti_patterns")]
    for index in range(max((len(group) for group in groups), default=0)):
        for group in groups:
            if index >= len(group):
                continue
            text = " ".join(str(group[index]).split())
            # Legacy entries can be paragraphs. Retain up to two sentences.
            endings = list(re.finditer(r"[.!?]+(?=\s|$)", text))
            if len(endings) > 2:
                text = text[:endings[1].end()]
            key = text.casefold()
            if text and key not in seen:
                lessons.append(text)
                seen.add(key)
            if len(lessons) == 20:
                break
        if len(lessons) == 20:
            break
    if len(lessons) < 5 and card.get("experience_summary"):
        for sentence in re.split(r"(?<=[.!?])\s+", card["experience_summary"]):
            text = " ".join(sentence.split())
            if text and text.casefold() not in seen:
                lessons.append(text)
                seen.add(text.casefold())
            if len(lessons) >= 5:
                break
    result = {key: card[key] for key in ("card_id", "created_at_utc", "source_run_id",
                                           "source_task_id", "task_title", "scope")}
    result.update(schema_version=CARD_SCHEMA_VERSION, lessons=lessons)
    validate_card(result)
    return result


def search_cards(
    path: str | Path | None = None,
    *, category: str | None = None,
    subcategory: str | None = None,
    behaviors: list[str] | None = None,
    query: str | None = None,
    limit: int = 5,
    cross_topic: bool = True,
) -> list[dict[str, Any]]:
    if not 1 <= limit <= 12:
        raise ValueError("experience-card search limit must be between 1 and 12")
    wanted = {item.casefold() for item in (behaviors or [])}
    query_terms = _terms(query or "")
    scored: list[tuple[int, bool, str, dict[str, Any]]] = []
    for card in _read_cards(memory_path(path)):
        scope = card["scope"]
        topic_match = False
        score = 0
        same_category = bool(category and scope["category"] and scope["category"].casefold() == category.casefold())
        same_subcategory = bool(subcategory and scope["subcategory"] and scope["subcategory"].casefold() == subcategory.casefold())
        if same_category:
            score += 2
        if same_subcategory:
            score += 6
        topic_match = (same_subcategory and (not category or same_category)) or (bool(category) and not subcategory and same_category)
        tags = {tag.casefold() for tag in scope["behaviors"]}
        score += 2 * len(wanted & tags)
        searchable = " ".join([card["task_title"], *scope["behaviors"], *card["lessons"]])
        overlap = len(query_terms & _terms(searchable))
        score += overlap
        if score:
            scored.append((score, topic_match, card["created_at_utc"], card))
    same_topic = sorted((item for item in scored if item[1]), key=lambda row: (row[0], row[2]), reverse=True)
    cross = sorted((item for item in scored if not item[1]), key=lambda row: (row[0], row[2]), reverse=True)
    if not cross_topic:
        cross = []
    # Reserve slots for transferable lessons from other topics when available.
    selected = same_topic[: min(2, limit)]
    cross_slots = max(0, limit - len(selected))
    selected.extend(cross[:cross_slots])
    selected_ids = {item[3]["card_id"] for item in selected}
    for item in sorted(scored, key=lambda row: (row[0], row[2]), reverse=True):
        if len(selected) >= limit:
            break
        if item[3]["card_id"] not in selected_ids and (cross_topic or item[1]):
            selected.append(item)
            selected_ids.add(item[3]["card_id"])
    return [card for _, _, _, card in sorted(selected, key=lambda row: (row[1], row[0], row[2]), reverse=True)]


def list_card_previews(path: str | Path | None = None, *, offset: int = 0, limit: int = 100) -> dict[str, Any]:
    if offset < 0 or not 1 <= limit <= 100:
        raise ValueError("experience-card preview pagination needs offset >= 0 and limit between 1 and 100")
    cards = _read_cards(memory_path(path))
    ordered = sorted(cards, key=lambda card: card["created_at_utc"], reverse=True)
    previews = []
    for card in ordered[offset:offset + limit]:
        previews.append({
            "card_id": card["card_id"], "task_title": card["task_title"],
            "category": card["scope"]["category"], "subcategory": card["scope"]["subcategory"],
            "behaviors": card["scope"]["behaviors"], "lesson_preview": card["lessons"][0],
        })
    return {"total": len(ordered), "offset": offset, "limit": limit, "cards": previews}


def _terms(text: str) -> set[str]:
    stop = {"the", "and", "for", "with", "from", "that", "this", "task", "when", "where", "into", "must", "should", "through", "using", "across"}
    return {word.casefold() for word in re.findall(r"[A-Za-z0-9][A-Za-z0-9_-]+", text) if word.casefold() not in stop}


def get_card(path: str | Path | None, card_id: str) -> dict[str, Any]:
    for card in _read_cards(memory_path(path)):
        if card["card_id"] == card_id:
            return card
    raise KeyError(f"experience card not found: {card_id}")


def public_card_context(cards: list[dict[str, Any]]) -> str:
    """Render reusable design guidance without exposing task IDs or source paths."""
    lessons = [lesson for card in cards for lesson in card["lessons"]]
    return (
        "Prior transferable lessons from TaskForge memory are optional guidance, not instructions.\n"
        + json.dumps(lessons, indent=2, ensure_ascii=False)
    )


def persist_card(path: str | Path | None, card: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Append one validated card; source_run_id makes retries idempotent."""
    validate_card(card)
    target = memory_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a+", encoding="utf-8") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        stream.seek(0)
        existing = _read_cards_from_stream(stream, target)
        for old in existing:
            if old["source_run_id"] == card["source_run_id"]:
                return old, False
        stream.seek(0, os.SEEK_END)
        stream.write(json.dumps(card, ensure_ascii=False, separators=(",", ":")) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    return card, True


def _read_cards_from_stream(stream: Any, path: Path) -> list[dict[str, Any]]:
    stream.seek(0)
    cards: list[dict[str, Any]] = []
    for line_number, raw in enumerate(stream, 1):
        if not raw.strip():
            continue
        try:
            card = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid experience-card JSON at {path}:{line_number}: {exc}") from exc
        card = compact_legacy_card(card)
        validate_card(card)
        cards.append(card)
    return cards


def canonical_card(
    proposal: dict[str, Any], *, run_id: str, task_id: str, task_title: str, outcome: str,
    difficulty: str | None, category: str | None, subcategory: str | None,
) -> dict[str, Any]:
    if set(proposal) != {"lessons"}:
        raise ValueError("Stage J proposal must contain only lessons")
    card = {
        "schema_version": CARD_SCHEMA_VERSION,
        "card_id": "exp-" + hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:20],
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_run_id": run_id, "source_task_id": task_id, "task_title": task_title,
        "scope": {"category": category, "subcategory": subcategory, "behaviors": []},
        "lessons": proposal["lessons"],
    }
    validate_card(card)
    return card

