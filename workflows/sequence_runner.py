"""Execute selected TaskForge stages using registered input/output contracts."""
from __future__ import annotations

import asyncio
import json
import copy
import inspect
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from stages.distribution import TopicDraw, draw_topic_batch

from .sequence import SequenceError, parse_stage_sequence
from .stage_registry import StageDefinition, get_stage_registry
from .batch_policy import BatchExecutionError, infrastructure_failure_kind


@dataclass
class PipelineContext:
    """Shared values and artifact paths passed from one stage to the next."""

    output_dir: Path
    options: Any
    distribution: dict[str, Any]
    progress: Callable[[dict[str, Any]], None] | None = None
    values: dict[str, Any] = field(default_factory=dict)
    artifacts: dict[str, Path] = field(default_factory=dict)
    output_dir_changed: Callable[[Path], None] | None = None
    candidate_id: str | None = None

    def emit(self, event: dict[str, Any]) -> None:
        if self.progress:
            value = dict(event)
            if self.candidate_id is not None:
                value.setdefault("candidate_id", self.candidate_id)
            self.progress(value)

    def emit_detail(self, event: dict[str, Any]) -> None:
        """Forward stage-internal progress without recording it as another stage row."""
        if self.progress:
            value = dict(event)
            if self.candidate_id is not None:
                value.setdefault("candidate_id", self.candidate_id)
            value["tracker_detail"] = True
            self.progress(value)

    def stage_dir(self, letter: str) -> Path:
        return self.output_dir / f"Stage {letter.upper()}"

    def write_json(self, path: Path, value: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


async def _invoke(definition: StageDefinition, context: PipelineContext) -> Any:
    result = definition.handler(context)
    if inspect.isawaitable(result):
        return await result
    return result


def _metadata_from_value(value: Any) -> tuple[str, str] | None:
    if isinstance(value, Mapping):
        category, subcategory = value.get("category"), value.get("subcategory")
    else:
        category = getattr(value, "category", None)
        subcategory = getattr(value, "subcategory", None)
    if isinstance(category, str) and category.strip() and isinstance(subcategory, str) and subcategory.strip():
        return category, subcategory
    return None


def _metadata_from_manifest(stage_h_output: Any) -> tuple[str, str] | None:
    if not isinstance(stage_h_output, (str, Path)):
        return None
    manifest_path = Path(stage_h_output) / "task-package" / "manifest.json"
    try:
        value = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return _metadata_from_value(value)


def _task_metadata(context: PipelineContext) -> tuple[str, str] | None:
    for key in ("topic", "idea", "edited_idea", "accepted_idea", "final_spec", "spec_draft"):
        metadata = _metadata_from_value(context.values.get(key))
        if metadata:
            return metadata
    metadata = _metadata_from_manifest(context.values.get("stage_h_output"))
    if metadata:
        return metadata
    stage_i_output = context.values.get("stage_i_output")
    if isinstance(stage_i_output, (str, Path)):
        try:
            report = json.loads((Path(stage_i_output) / "report.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return _metadata_from_manifest(report.get("stage_h_output"))
    return None


def _allocate_task_output(base_dir: Path, metadata: tuple[str, str] | None) -> Path:
    base_dir.mkdir(parents=True, exist_ok=True)
    category, subcategory = metadata or ("Task", "Uncategorized")
    stem = re.sub(r"[^A-Za-z0-9]+", "_", f"{category}_{subcategory}").strip("_") or "Task"
    suffix = 1
    while True:
        name = stem if suffix == 1 else f"{stem}_{suffix}"
        candidate = base_dir / name
        try:
            candidate.mkdir()
            return candidate
        except FileExistsError:
            suffix += 1


async def run_sequence(
    sequence: str,
    context: PipelineContext,
    *,
    registry: dict[str, StageDefinition] | None = None,
) -> PipelineContext:
    """Validate and run a sequence, recording each stage's outputs in context."""
    stages = registry or get_stage_registry()
    contracts = {letter: definition.contract for letter, definition in stages.items()}
    try:
        ordered = parse_stage_sequence(sequence, contracts, context.values.keys())
    except SequenceError:
        raise

    count = 1 if context.values else max(1, int(getattr(context.options, "count", 1)))
    base_output_dir = context.output_dir
    candidate_failures: list[dict[str, Any]] = []
    previous_infrastructure_failure: tuple[str, str] | None = None
    stopped_early = False
    for index in range(1, count + 1):
        current = context
        if count > 1:
            options = copy.copy(context.options)
            current = PipelineContext(
                output_dir=base_output_dir, options=options,
                distribution=context.distribution, progress=context.progress,
                values={}, output_dir_changed=context.output_dir_changed,
            )
        if "A" in ordered or (ordered[0] == "B" and "topic" not in current.values):
            current.values["topic"] = draw_topic_batch(1, current.distribution)[0]
        resumed_output = bool(current.values.pop("_resume_output", False))
        task_output_dir = base_output_dir if resumed_output else _allocate_task_output(base_output_dir, _task_metadata(current))
        current.output_dir = task_output_dir
        current.candidate_id = str(task_output_dir.resolve())
        if current.output_dir_changed:
            current.output_dir_changed(task_output_dir)
        current.values["sequence"] = "".join(ordered)
        run_record_path = current.output_dir / "run.json"
        prior_completed: list[str] = []
        if resumed_output:
            try:
                prior_completed = json.loads(run_record_path.read_text(encoding="utf-8")).get("completed_stages", [])
            except (OSError, json.JSONDecodeError):
                prior_completed = []
        completed: list[str] = list(prior_completed)
        effective_sequence = "".join(dict.fromkeys([*completed, *ordered]))
        current.write_json(run_record_path, {
            "sequence": effective_sequence, "status": "running", "completed_stages": completed,
        })
        candidate_failed = False
        for letter in ordered:
            definition = stages[letter]
            current.emit({"stage": letter, "state": "started", "message": f"running Stage {letter}"})
            try:
                produced = await _invoke(definition, current)
                if isinstance(produced, dict):
                    current.values.update(produced)
                missing_outputs = sorted(definition.provides - current.values.keys())
                if missing_outputs:
                    raise RuntimeError(
                        f"Stage {letter} did not provide its declared output(s): "
                        + ", ".join(missing_outputs)
                    )
                completed.append(letter)
                cost_key = {
                    "A": "topic", "B": "idea", "C": "edited_idea", "D": "novelty_review",
                    "E": "preflight", "F": "spec_draft", "G": "final_spec",
                    "H": "stage_h_output", "I": "stage_i_output", "J": "stage_j_report",
                }.get(letter)
                artifact = current.artifacts.get(cost_key) if cost_key else None
                current.emit({"stage": letter, "state": "completed", "message": f"Stage {letter} completed",
                              "artifact": str(artifact) if artifact else None})
            except Exception as exc:
                current.emit({"stage": letter, "state": "failed", "message": f"{type(exc).__name__}: {exc}"})
                current.write_json(current.output_dir / "run.json", {
                    "sequence": effective_sequence, "status": "failed", "completed_stages": completed,
                    "failed_stage": letter,
                    "error_type": type(exc).__name__, "error": str(exc),
                    "artifacts": {name: str(path) for name, path in current.artifacts.items()},
                })
                infrastructure_kind = infrastructure_failure_kind(exc)
                from infra.json_repair_agent import RepairAgentStop
                repair_stop = isinstance(exc, RepairAgentStop)
                failure = {
                    "candidate": index,
                    "candidate_id": current.candidate_id,
                    "output_dir": str(current.output_dir),
                    "failed_stage": letter,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "infrastructure_kind": infrastructure_kind,
                }
                if repair_stop:
                    failure["batch_stopped"] = True
                    failure["stop_reason"] = "repair agent determined the model output was not repairable"
                    stopped_early = True
                if infrastructure_kind:
                    signature = (letter, infrastructure_kind)
                    repeated_infrastructure = signature == previous_infrastructure_failure
                    previous_infrastructure_failure = signature
                    failure["batch_stopped"] = repair_stop or infrastructure_kind in {
                        "provider_auth_or_billing", "docker_infrastructure", "mcp_infrastructure"
                    } or repeated_infrastructure
                    if failure["batch_stopped"]:
                        failure["stop_reason"] = (
                            f"shared {infrastructure_kind} failure" if not repeated_infrastructure
                            else f"repeated {infrastructure_kind} failure at Stage {letter}"
                        )
                        stopped_early = True
                else:
                    previous_infrastructure_failure = None
                candidate_failures.append(failure)
                candidate_failed = True
                break
        if stopped_early:
            break
        if candidate_failed:
            continue
        summary = {
            "sequence": effective_sequence, "status": "completed",
            "completed_stages": completed,
            "artifacts": {name: str(path) for name, path in current.artifacts.items()},
        }
        current.write_json(current.output_dir / "run.json", summary)
        previous_infrastructure_failure = None
    if candidate_failures:
        campaign = {
            "sequence": "".join(ordered), "status": "failed",
            "requested_candidates": count, "failed_candidates": len(candidate_failures),
            "stopped_early": stopped_early, "failures": candidate_failures,
        }
        base_output_dir.mkdir(parents=True, exist_ok=True)
        context.write_json(base_output_dir / "campaign.json", campaign)
        raise BatchExecutionError(candidate_failures, stopped_early=stopped_early)
    return context


def legacy_stage_handlers() -> dict[str, Callable[[PipelineContext], Any]]:
    """Adapt current stage APIs to the context-based execution contract."""
    async def stage_a(ctx: PipelineContext) -> dict[str, Any]:
        topic = ctx.values["topic"]
        path = ctx.stage_dir("A") / "topic.json"
        ctx.write_json(path, {"topic_draw": topic.to_dict()})
        ctx.artifacts["topic"] = path
        return {"topic": topic}

    async def generate_idea(
        ctx: PipelineContext,
        topic: Any,
        attempt: int,
        feedback: str | None = None,
        prior_idea: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], Path]:
        from stages.stage_b import run_stage_b

        mcp = _required_file(ctx.options.mcp_config, "Stage B requires --mcp-config")
        output = ctx.stage_dir("B") if attempt == 1 else ctx.output_dir / "stage-b" / f"retry-{attempt:02d}"
        paths = await run_stage_b(
            [topic], output, mcp, revision_feedback=feedback,
            prior_idea=prior_idea, draw_index_start=attempt, progress=ctx.emit_detail,
        )
        idea_path = paths[0]
        ctx.values["idea_attempt"] = attempt
        return json.loads(idea_path.read_text(encoding="utf-8")), idea_path

    async def stage_b(ctx: PipelineContext) -> dict[str, Any]:
        topic = ctx.values.get("topic")
        if topic is None:
            from stages.distribution import draw_topic_batch
            topic = draw_topic_batch(1, ctx.distribution)[0]
            ctx.values["topic"] = topic
        idea, path = await generate_idea(ctx, topic, 1)
        ctx.artifacts["idea"] = path
        return {"idea": idea, "idea_path": path}

    async def stage_c(ctx: PipelineContext) -> dict[str, Any]:
        from stages.distribution import TopicDraw
        from stages.stage_c import review_idea

        idea = ctx.values["idea"]
        topic = ctx.values.get("topic") or TopicDraw(str(idea["category"]), str(idea["subcategory"]), 0, 0, 0)
        review = None
        for attempt in range(1, 3):
            review = await review_idea(
                topic, idea, progress=ctx.emit_detail,
                transcript_path=ctx.stage_dir("C") / "tool_calls.md",
            )
            if review.get("decision") != "restart":
                break
            if attempt == 2:
                raise RuntimeError("Stage C requested two idea restarts; candidate could not proceed")
            idea, idea_path = await generate_idea(
                ctx, topic, int(ctx.values.get("idea_attempt", 1)) + 1,
                review["restart_feedback"], idea,
            )
            ctx.values.update({"idea": idea, "idea_path": idea_path})
            ctx.artifacts["idea"] = idea_path
        assert review is not None
        if review.get("decision") == "restart":
            raise RuntimeError("Stage C could not produce a reviewable idea")
        edited = review["edited_idea"]
        path = ctx.stage_dir("C") / "idea-after-editor.json"
        ctx.write_json(path, edited)
        ctx.write_json(ctx.stage_dir("C") / "editor-review.json", review)
        ctx.artifacts["edited_idea"] = path
        return {"edited_idea": edited, "idea": edited, "idea_path": path}

    async def stage_d(ctx: PipelineContext) -> dict[str, Any]:
        from stages.distribution import TopicDraw
        from infra.mcp_runtime import MCPRuntime, load_mcp_config
        from stages.stage_d import review_novelty

        mcp = _required_file(ctx.options.mcp_config, "Stage D requires --mcp-config")
        idea = ctx.values["edited_idea"]
        topic = ctx.values.get("topic") or TopicDraw(str(idea["category"]), str(idea["subcategory"]), 0, 0, 0)
        config = load_mcp_config(str(mcp))
        review = None
        for attempt in range(1, 3):
            async with MCPRuntime(config) as runtime:
                review = await review_novelty(
                    runtime, topic, idea, progress=ctx.emit_detail,
                    transcript_path=ctx.stage_dir("D") / "tool_calls.md",
                )
            if review.get("decision") == "accept":
                break
            if attempt == 2:
                raise RuntimeError("Stage D rejected two ideas; candidate could not proceed")
            idea, idea_path = await generate_idea(
                ctx, topic, attempt + 2, review["revision_feedback"], idea,
            )
            ctx.values.update({"idea": idea, "idea_path": idea_path})
            ctx.artifacts["idea"] = idea_path
            editor_result = await stage_c(ctx)
            idea = editor_result["edited_idea"]
            ctx.values.update(editor_result)
        assert review is not None
        path = ctx.stage_dir("D") / "novelty-review.json"
        ctx.write_json(path, review)
        if review.get("decision") != "accept":
            raise RuntimeError("Stage D rejected the idea; revise it and rerun from Stage B")
        accepted_path = ctx.stage_dir("D") / "accepted-idea.json"
        ctx.write_json(accepted_path, idea)
        ctx.artifacts.update({"novelty_review": path, "accepted_idea": accepted_path})
        return {"accepted_idea": idea, "idea": idea, "idea_path": accepted_path}

    async def stage_e(ctx: PipelineContext) -> dict[str, Any]:
        from stages.stage_e import run_stage_e

        idea = ctx.values.get("accepted_idea", ctx.values.get("idea"))
        report = run_stage_e(idea, ctx.stage_dir("E"), ctx.options.baseline_config)
        if not report.get("passed"):
            raise RuntimeError(f"Stage E did not pass: {report.get('summary', report.get('status', 'unknown'))}")
        path = ctx.stage_dir("E") / "preflight.json"
        ctx.artifacts["preflight"] = path
        return {"preflight": report, "preflight_path": path}

    async def stage_f(ctx: PipelineContext) -> dict[str, Any]:
        from stages.stage_f import expand_task_spec

        mcp = _required_file(ctx.options.mcp_config, "Stage F requires --mcp-config")
        idea = ctx.values.get("accepted_idea", ctx.values.get("idea"))
        spec, metadata, attempts = await asyncio.to_thread(
            expand_task_spec, None, idea, ctx.values["preflight"], mcp,
            ctx.stage_dir("F") / "agent-session", ctx.emit_detail,
        )
        path = ctx.stage_dir("F") / "task-spec.json"
        ctx.write_json(path, spec)
        ctx.write_json(ctx.stage_dir("F") / "provenance.json", metadata)
        ctx.artifacts["spec_draft"] = path
        return {"spec_draft": spec, "spec_path": path, "spec_attempts": attempts}

    async def stage_g(ctx: PipelineContext) -> dict[str, Any]:
        from stages.stage_g import review_and_revise_spec

        idea = ctx.values.get("accepted_idea", ctx.values.get("idea"))
        spec = ctx.values["spec_draft"]
        current = spec
        rounds = []
        for number in range(1, 4):
            round_dir = ctx.stage_dir("G") / f"reviewer-{number}"
            revised, review, metadata, attempts = await asyncio.to_thread(
                review_and_revise_spec, None, idea, ctx.values["preflight"], current, round_dir / "agent-session",
                ctx.emit_detail,
            )
            ctx.write_json(round_dir / "task-spec.json", revised)
            ctx.write_json(round_dir / "review.json", review)
            ctx.write_json(round_dir / "provenance.json", metadata)
            rounds.append({"reviewer": number, **review})
            current = revised
            if review.get("decision") == "clarification_required":
                raise RuntimeError("Stage G requires author clarification; sequence stopped")
            if review.get("decision") == "approved":
                break
        final_path = ctx.stage_dir("G") / "revised-task-spec.json"
        status_path = ctx.stage_dir("G") / "status.json"
        ctx.write_json(final_path, current)
        ctx.write_json(ctx.stage_dir("G") / "review.json", {"rounds": rounds})
        ctx.write_json(status_path, {"status": "spec_approved_by_reviser_loop", "task_spec": str(final_path)})
        ctx.artifacts.update({"final_spec": final_path, "approval_status": status_path})
        return {"final_spec": current, "spec_path": final_path, "approval_status": status_path}

    async def stage_h(ctx: PipelineContext) -> dict[str, Any]:
        from stages.stage_h.task_package_generation import run_task_package_generation

        spec_path = _path_value(ctx.values.get("spec_path"), "spec_path")
        approval = _path_value(ctx.values.get("approval_status"), "approval_status")
        output = ctx.stage_dir("H")
        manifest = await run_task_package_generation(
            spec_path, approval, output, stage_e_report=ctx.values.get("preflight"), progress=ctx.emit_detail,
        )
        ctx.artifacts["stage_h_output"] = manifest
        return {"stage_h_output": output, "manifest": manifest}

    async def stage_i(ctx: PipelineContext) -> dict[str, Any]:
        from stages.stage_i.refinement_loop import STAGE_I_ENTRY_WAIT_SECONDS, run_refinement_loop

        source = _path_value(ctx.values.get("stage_h_output"), "stage_h_output")
        output = ctx.stage_dir("I")
        ctx.emit_detail({
            "stage": "I/startup", "state": "waiting",
            "message": (
                f"Waiting {STAGE_I_ENTRY_WAIT_SECONDS} seconds before initial Stage I package "
                "verification and runtime image build"
            ),
        })
        # Keep the entry delay cancellable so Ctrl-C does not leave a sleeping
        # synchronous worker behind while asyncio shuts down its executor.
        await asyncio.sleep(STAGE_I_ENTRY_WAIT_SECONDS)
        report = await asyncio.to_thread(
            run_refinement_loop, source, output, ctx.options.lineage_memory,
            progress=ctx.emit_detail, experience_memory_path=ctx.options.experience_memory,
            initial_wait_seconds=STAGE_I_ENTRY_WAIT_SECONDS,
        )
        ctx.artifacts["stage_i_output"] = report
        return {"stage_i_output": output, "stage_i_report": report}

    async def stage_j(ctx: PipelineContext) -> dict[str, Any]:
        from stages.stage_j.experience_card_creation import run_experience_card_creation

        source = _path_value(ctx.values.get("stage_i_output"), "stage_i_output")
        output = ctx.stage_dir("J")
        report = run_experience_card_creation(source, output, ctx.options.experience_memory,
                                        progress=ctx.emit_detail)
        ctx.artifacts["stage_j_report"] = report
        return {"stage_j_report": report}

    def _required_file(value: Path | None, message: str) -> Path:
        if value is None or not value.is_file():
            raise ValueError(message)
        return value

    def _path_value(value: Any, name: str) -> Path:
        if isinstance(value, Path):
            return value
        if isinstance(value, str):
            return Path(value)
        raise ValueError(f"Stage requires a {name} artifact")

    return dict(zip("ABCDEFGHIJ", (stage_a, stage_b, stage_c, stage_d, stage_e,
                                    stage_f, stage_g, stage_h, stage_i, stage_j)))
