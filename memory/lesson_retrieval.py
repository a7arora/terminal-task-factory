"""Lesson-only semantic search and uniform sampling for authoring agents."""
from __future__ import annotations

from functools import lru_cache
import random
from pathlib import Path
from typing import Any

from .experience_memory import _read_cards, memory_path

MODEL_NAME = "BAAI/bge-small-en-v1.5"
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "
MAX_LESSONS = 20


def _validate_count(count: int) -> None:
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= MAX_LESSONS:
        raise ValueError("count must be an integer between 1 and 20")


def all_lessons(path: str | Path | None = None) -> tuple[str, ...]:
    return tuple(lesson for card in _read_cards(memory_path(path)) for lesson in card["lessons"])


@lru_cache(maxsize=1)
def _model() -> tuple[Any, Any]:
    try:
        from transformers import AutoModel, AutoTokenizer
    except ImportError as exc:
        raise RuntimeError("Install torch and transformers for semantic lesson retrieval") from exc
    tokenizer = AutoTokenizer.from_pretrained(MODEL_NAME)
    model = AutoModel.from_pretrained(MODEL_NAME).to("cpu").eval()
    return tokenizer, model


def _encode(texts: list[str]) -> Any:
    import torch
    import torch.nn.functional as functional

    tokenizer, model = _model()
    batches = []
    with torch.inference_mode():
        for start in range(0, len(texts), 32):
            inputs = tokenizer(texts[start:start + 32], padding=True, truncation=True,
                               max_length=512, return_tensors="pt")
            # BGE uses the last-layer CLS representation, normalized to unit length.
            vectors = model(**inputs).last_hidden_state[:, 0]
            batches.append(functional.normalize(vectors, p=2, dim=1).cpu().numpy())
    import numpy
    return numpy.concatenate(batches, axis=0)


@lru_cache(maxsize=4)
def _lesson_vectors(lessons: tuple[str, ...]) -> Any:
    # The tuple changes whenever the memory file's lessons change.
    return _encode(list(lessons))


def get_transferable_lessons(query: str, count: int = 5, *, path: str | Path | None = None) -> list[str]:
    _validate_count(count)
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must be non-empty text")
    lessons = all_lessons(path)
    if not lessons:
        return []
    vectors = _lesson_vectors(lessons)
    query_vector = _encode([QUERY_PREFIX + query.strip()])[0]
    scores = vectors @ query_vector
    ranked = sorted(range(len(lessons)), key=lambda i: (-float(scores[i]), i))
    return [lessons[i] for i in ranked[:count]]


def get_random_transferable_lessons(count: int = 5, *, path: str | Path | None = None) -> list[str]:
    _validate_count(count)
    lessons = all_lessons(path)
    return random.sample(lessons, min(count, len(lessons)))
