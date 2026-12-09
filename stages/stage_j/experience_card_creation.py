"""Stage J: distill a completed refinement run into a shared experience card."""
from __future__ import annotations

import json
from pathlib import Path
from infra.pipeline_limits import agent_limits
from typing import Any, Callable

from memory.experience_memory import canonical_card, memory_path, persist_card
from ._experience_card_agent import ExperienceCardAgent
from infra.json_repair_agent import RepairAgentStop


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def run_experience_card_creation(
    stage_i_output: Path,
    output_dir: Path | None = None,
    experience_memory_path: Path | None = None,
    *,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> Path:
    """Create a card from a terminal Stage I report; card failure does not alter its disposition."""
    stage_i_output = stage_i_output.resolve()
    output_dir = (output_dir or stage_i_output.parent / "stage-j").resolve()
    if output_dir.exists():
        raise FileExistsError(f"Stage J output already exists: {output_dir}")
    report = json.loads((stage_i_output / "report.json").read_text(encoding="utf-8"))
    if not isinstance(report.get("status"), str) or not report["status"] or report.get("status") == "failed":
        raise ValueError("Stage J requires a Stage I run with a terminal disposition")
    stage_h_output = Path(str(report.get("stage_h_output", stage_i_output.parent / "stage-h"))).resolve()
    manifest = json.loads((stage_h_output / "task-package" / "manifest.json").read_text(encoding="utf-8"))
    task_id = str(manifest.get("task_id") or report.get("task_id") or "unknown-task")
    memory_file = memory_path(experience_memory_path)
    agent_output = output_dir / "experience-card-agent"
    limits = agent_limits("J", "experience_card_distiller")

    def emit(event: dict[str, Any]) -> None:
        if progress:
            progress({"stage": "J", **event})

    output_dir.mkdir(parents=True, exist_ok=True)
    card_status: dict[str, Any]
    try:
        emit({"state": "started", "message": f"distilling the completed run into one shared experience card; budget cap ${limits['cost_limit_usd']:.2f}"})
        prompt_path = Path(__file__).resolve().parents[2] / "prompts" / "stage_j_experience_card_creation.md"
        run_root = stage_i_output.parent.resolve()
        task_title = str(manifest.get("title") or manifest.get("task_title") or task_id)
        outcome = str(report.get("status"))
        category = manifest.get("category") if isinstance(manifest.get("category"), str) else None
        subcategory = manifest.get("subcategory") if isinstance(manifest.get("subcategory"), str) else None

        def validate_proposal(proposal: dict[str, Any]) -> dict[str, Any]:
            references = list(proposal.get("evidence", []))
            for causal in proposal.get("pipeline_causal_analysis", []):
                if isinstance(causal, dict):
                    references.extend({"artifact": path} for path in causal.get("evidence_artifacts", []))
            for reference in references:
                relative = Path(str(reference.get("artifact", "")))
                if relative.is_absolute() or ".." in relative.parts or not relative.parts:
                    raise ValueError("experience-card evidence path must be relative to the candidate run")
                target = run_root.joinpath(relative)
                resolved = target.resolve()
                if resolved != run_root and run_root not in resolved.parents:
                    raise ValueError("experience-card evidence path escapes the candidate run")
                if any(part.is_symlink() for part in [target, *target.parents] if part != run_root):
                    raise ValueError("experience-card evidence cannot reference symlinked artifacts")
                if not resolved.is_file():
                    raise ValueError(f"experience-card evidence artifact does not exist: {relative.as_posix()}")
            canonical_card(
                proposal, run_id=str(output_dir), task_id=task_id, task_title=task_title,
                outcome=outcome, difficulty=report.get("difficulty"), category=category,
                subcategory=subcategory,
            )
            return proposal

        distillation = ExperienceCardAgent(
            agent_output, stage_i_output.parent, experience_memory_path,
            max_cost_usd=limits["cost_limit_usd"], timeout_seconds=limits["time_limit_seconds"],
            proposal_validator=validate_proposal,
            progress=progress,
        ).run(prompt_path.read_text(encoding="utf-8"))
        card_status: dict[str, Any] = {key: distillation.get(key) for key in (
            "status", "model", "elapsed_seconds", "time_limit_seconds", "max_cost_usd",
            "estimated_glm_cost_usd", "glm_accounting", "tool_call_count", "error",
        )}
        if distillation.get("status") == "completed" and isinstance(distillation.get("proposal"), dict):
            proposal = distillation["proposal"]
            run_root = stage_i_output.parent.resolve()
            references = list(proposal.get("evidence", []))
            for causal in proposal.get("pipeline_causal_analysis", []):
                if isinstance(causal, dict):
                    references.extend({"artifact": path} for path in causal.get("evidence_artifacts", []))
            for reference in references:
                relative = Path(str(reference.get("artifact", "")))
                if relative.is_absolute() or ".." in relative.parts or not relative.parts:
                    raise ValueError("experience-card evidence path must be relative to the candidate run")
                target = run_root.joinpath(relative)
                resolved = target.resolve()
                if resolved != run_root and run_root not in resolved.parents:
                    raise ValueError("experience-card evidence path escapes the candidate run")
                if any(part.is_symlink() for part in [target, *target.parents] if part != run_root):
                    raise ValueError("experience-card evidence cannot reference symlinked artifacts")
                if not resolved.is_file():
                    raise ValueError(f"experience-card evidence artifact does not exist: {relative.as_posix()}")
            card = canonical_card(
                proposal, run_id=str(output_dir), task_id=task_id,
                task_title=str(manifest.get("title") or manifest.get("task_title") or task_id),
                outcome=str(report.get("status")), difficulty=report.get("difficulty"),
                category=manifest.get("category") if isinstance(manifest.get("category"), str) else None,
                subcategory=manifest.get("subcategory") if isinstance(manifest.get("subcategory"), str) else None,
            )
            stored, created = persist_card(experience_memory_path, card)
            card_status.update({"status": "stored", "card_id": stored["card_id"], "created": created,
                                "memory_file": str(memory_file)})
            emit({"state": "completed", "message": f"experience card {'created' if created else 'already exists'}: {stored['card_id']}",
                  "artifact": str(agent_output / "result.json")})
        else:
            card_status["status"] = "failed"
            emit({"state": "failed", "message": f"experience card unavailable: {distillation.get('error') or 'distiller returned no card'}"})
    except RepairAgentStop:
        raise
    except Exception as exc:
        card_status = {"status": "failed", "error": f"{type(exc).__name__}: {exc}", "max_cost_usd": limits["cost_limit_usd"]}
        emit({"state": "failed", "message": f"experience-card creation failed: {type(exc).__name__}: {exc}"})
    result = {"status": card_status["status"], "task_id": task_id,
              "stage_i_report": str(stage_i_output / "report.json"), "experience_card": card_status}
    _write_json(output_dir / "report.json", result)
    report_path = output_dir / "report.json"
    _write_json(output_dir / "status.json", {"status": result["status"], "report": str(report_path.resolve())})
    emit({"state": "completed" if result["status"] == "stored" else "failed",
          "message": f"Stage J {result['status']}", "artifact": str(report_path)})
    return report_path
