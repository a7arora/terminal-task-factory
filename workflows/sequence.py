"""Stage-sequence parsing and dependency validation."""
from __future__ import annotations

from dataclasses import dataclass
import string
from typing import Iterable, Mapping


class SequenceError(ValueError):
    """A requested stage sequence is malformed or cannot be satisfied."""


@dataclass(frozen=True)
class StageContract:
    letter: str
    requires: frozenset[str] = frozenset()
    provides: frozenset[str] = frozenset()


def parse_stage_sequence(
    value: str,
    contracts: Mapping[str, StageContract],
    initially_available: Iterable[str] = (),
) -> tuple[str, ...]:
    """Parse a sequence of registered stage letters in chronological order.

    Stage ordering is alphabetical by design. Dependencies are checked against
    outputs from prior selected stages and artifacts supplied at run start.
    """
    sequence = "".join(value.split()).upper()
    if not sequence:
        raise SequenceError("stage sequence cannot be empty")
    if any(letter not in string.ascii_uppercase for letter in sequence):
        raise SequenceError("stage sequence must contain A-Z letters only, for example ABCDE")
    repeated = sorted({letter for letter in sequence if sequence.count(letter) > 1})
    if repeated:
        raise SequenceError(f"stage letters cannot repeat: {', '.join(repeated)}")
    unknown = [letter for letter in sequence if letter not in contracts]
    if unknown:
        raise SequenceError(f"no registered stage handler for: {', '.join(unknown)}")
    if tuple(sequence) != tuple(sorted(sequence)):
        raise SequenceError("stages must be in chronological alphabetical order")

    available = set(initially_available)
    for letter in sequence:
        contract = contracts[letter]
        missing = sorted(contract.requires - available)
        if missing:
            raise SequenceError(
                f"Stage {letter} requires {', '.join(missing)}; "
                "include the earlier stage(s) or provide the required input artifact"
            )
        available.update(contract.provides)
    return tuple(sequence)
