"""Stage contracts and handlers.

New stage modules can opt into automatic discovery by exporting ``STAGE_SPEC``
with ``letter``, ``requires`` and ``provides`` fields and a ``run_stage(ctx)``
callable. Existing TaskForge stage modules are adapted here while they migrate
to that small contract.
"""
from __future__ import annotations

import importlib
import pkgutil
import importlib.util
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .sequence import StageContract

StageHandler = Callable[[Any], Any | Awaitable[Any]]


@dataclass(frozen=True)
class StageDefinition:
    letter: str
    requires: frozenset[str]
    provides: frozenset[str]
    handler: StageHandler
    source: str

    @property
    def contract(self) -> StageContract:
        return StageContract(self.letter, self.requires, self.provides)


def _discover_protocol_stages() -> dict[str, StageDefinition]:
    """Load future stage modules that implement the documented stage protocol."""
    import stages

    found: dict[str, StageDefinition] = {}
    for module_info in pkgutil.iter_modules(stages.__path__, prefix="stages."):
        module_basename = module_info.name.rsplit(".", 1)[-1]
        if not re.fullmatch(r"stage_[A-Za-z]", module_basename):
            continue
        module = importlib.import_module(module_info.name)
        spec = getattr(module, "STAGE_SPEC", None)
        handler = getattr(module, "run_stage", None)
        if not isinstance(spec, dict) or not callable(handler):
            continue
        letter = spec.get("letter")
        if not isinstance(letter, str) or len(letter) != 1 or not letter.isalpha():
            raise ValueError(f"{module_info.name}.STAGE_SPEC.letter must be one alphabetic character")
        found[letter.upper()] = StageDefinition(
            letter.upper(), frozenset(spec.get("requires", ())),
            frozenset(spec.get("provides", ())), handler, module_info.name,
        )
    return found


def _legacy_stages() -> dict[str, StageDefinition]:
    """Adapters for the current stage modules; new stages use STAGE_SPEC."""
    from .sequence_runner import legacy_stage_handlers

    requirements = {
        "A": ((), ("topic",)),
        "B": ((), ("idea",)),
        "C": (("idea",), ("edited_idea",)),
        "D": (("edited_idea",), ("accepted_idea",)),
        "E": (("accepted_idea",), ("preflight",)),
        "F": (("accepted_idea", "preflight"), ("spec_draft",)),
        "G": (("accepted_idea", "preflight", "spec_draft"), ("final_spec", "approval_status")),
        "H": (("final_spec", "approval_status", "preflight"), ("stage_h_output",)),
        "I": (("stage_h_output",), ("stage_i_output",)),
        "J": (("stage_i_output",), ("stage_j_report",)),
    }
    modules = {
        "A": "stages.stage_a",
        "B": "stages.stage_b",
        "C": "stages.stage_c",
        "D": "stages.stage_d",
        "E": "stages.stage_e",
        "F": "stages.stage_f",
        "G": "stages.stage_g",
        "H": "stages.stage_h.task_package_generation",
        "I": "stages.stage_i.refinement_loop",
        "J": "stages.stage_j.experience_card_creation",
    }
    result: dict[str, StageDefinition] = {}
    for letter, handler in legacy_stage_handlers().items():
        module_name = modules.get(letter)
        if letter not in requirements or module_name is None or importlib.util.find_spec(module_name) is None:
            continue
        if letter == "H":
            # Resolve Stage H before a full campaign starts. Its handler is
            # otherwise imported lazily only after Stages A-G have completed,
            # so a missing or moving module can waste an entire candidate run.
            importlib.import_module(module_name)
        requires, provides = requirements[letter]
        result[letter] = StageDefinition(letter, frozenset(requires), frozenset(provides), handler, module_name)
    # Protocol modules take precedence, so a renamed/replaced stage can own its
    # letter without a change to the runner or this adapter table.
    result.update(_discover_protocol_stages())
    return dict(sorted(result.items()))


def get_stage_registry() -> dict[str, StageDefinition]:
    return _legacy_stages()
