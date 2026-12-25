import numpy as np
import pytest

from memory import lesson_retrieval as retrieval


@pytest.fixture
def lessons(monkeypatch):
    values = ("alpha", "beta", "gamma", "delta", "epsilon", "zeta")
    monkeypatch.setattr(retrieval, "all_lessons", lambda path=None: values)
    retrieval._lesson_vectors.cache_clear()
    yield values
    retrieval._lesson_vectors.cache_clear()


def test_semantic_search_ranks_individual_lessons(monkeypatch, lessons):
    def encode(texts):
        return np.array([[1.0, 0.0] if text in {"beta", "delta"} or text.startswith(retrieval.QUERY_PREFIX)
                         else [0.0, 1.0] for text in texts])

    monkeypatch.setattr(retrieval, "_encode", encode)
    assert retrieval.get_transferable_lessons("a query", 2) == ["beta", "delta"]
    assert len(retrieval.get_transferable_lessons("a query", 20)) == len(lessons)


def test_random_samples_flat_population_without_card_quotas(monkeypatch, lessons):
    seen = []

    def sample(population, count):
        seen.extend(population)
        return list(population[:count])

    monkeypatch.setattr(retrieval.random, "sample", sample)
    assert retrieval.get_random_transferable_lessons(20) == list(lessons)
    assert seen == list(lessons)


@pytest.mark.parametrize("count", [0, 21, -1, True, 1.5])
def test_reject_invalid_counts(count):
    with pytest.raises(ValueError):
        retrieval.get_random_transferable_lessons(count)
    with pytest.raises(ValueError):
        retrieval.get_transferable_lessons("query", count)


def test_empty_query_rejected():
    with pytest.raises(ValueError):
        retrieval.get_transferable_lessons("  ", 5)
