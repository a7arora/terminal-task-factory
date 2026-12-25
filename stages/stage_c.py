"""Step C: independently review and minimally edit a generated idea."""
# Reconstructed approximately from the preserved Python 3.14 bytecode.

from __future__ import annotations
from infra.validation_diagnostics import validation_error_message
from infra.json_validation import validate_response_schema, validate_checks
from stages.response_schemas import C_RESPONSE, IDEA
import asyncio
import json
import hashlib
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from .distribution import TopicDraw
from memory.lesson_tools import lesson_tool_definitions, call_lesson_tool_async
from infra.authoring_agent import (
    BoundedAuthoringAgent, REVIEW_COST_LIMIT_USD, REVIEW_TIME_LIMIT_SECONDS,
    REVIEW_URGENT_COST_THRESHOLD_USD, REVIEW_URGENT_ELAPSED_THRESHOLD_SECONDS,
    REVIEW_WARNING_COST_THRESHOLD_USD, REVIEW_WARNING_ELAPSED_THRESHOLD_SECONDS,
)
from infra.json_repair_agent import repair_json_output
from infra.json_response import parse_json_object_response
from infra.calibration import inject_generator_playbook
from infra.backends.claude.provider_config import GLM_CLAUDE_CODE_MODEL
from infra.pipeline_limits import agent_limits, model_token_limit, warning_threshold_fraction
_LIMITS = agent_limits("C", "idea_review")
REVIEW_COST_LIMIT_USD = _LIMITS["cost_limit_usd"]
REVIEW_TIME_LIMIT_SECONDS = _LIMITS["time_limit_seconds"]
REVIEW_URGENT_COST_THRESHOLD_USD = _LIMITS["urgent_tool_cutoff_cost_usd"]
REVIEW_URGENT_ELAPSED_THRESHOLD_SECONDS = _LIMITS["urgent_tool_cutoff_seconds"]
REVIEW_WARNING_COST_THRESHOLD_USD = REVIEW_COST_LIMIT_USD * warning_threshold_fraction()
REVIEW_WARNING_ELAPSED_THRESHOLD_SECONDS = REVIEW_TIME_LIMIT_SECONDS * warning_threshold_fraction()
MODEL_ID = GLM_CLAUDE_CODE_MODEL
PROMPTS_DIR = (Path(__file__).resolve().parents[1] / 'prompts')
from .idea_dependency_graph import validate_edge_audit
import copy

IDEA_FIELDS = {'category', 'core_challenge', 'difficulty_rationale', 'environment_sketch', 'expected_deliverable', 'feasibility_rationale', 'objective', 'repository_selection', 'risks', 'scenario', 'subcategory', 'title', 'verification_approach', 'solver_must_derive', 'solver_is_told', 'dependency_graph'}
IMMUTABLE_IDEA_FIELDS = ('category', 'subcategory', 'repository_selection', 'solver_must_derive', 'solver_is_told', 'dependency_graph', 'history_plan')

def _parse_json(text):
    return parse_json_object_response(text, source='Stage C response')

def render_editor_prompt(topic, idea, prior_feedback=None, calibration_version="v1"):
    template = (PROMPTS_DIR / 'stage_c_idea_editor.md').read_text(encoding='utf-8')
    rendered = template.replace('{{CATEGORY}}', topic.category).replace('{{SUBCATEGORY}}', topic.subcategory).replace('{{IDEA_JSON}}', json.dumps(idea, indent=2, ensure_ascii=False)).replace('{{PRIOR_EDITOR_FEEDBACK}}', (prior_feedback or 'None; this is the first idea for this draw.'))
    return inject_generator_playbook(rendered, calibration_version)

def _response_text(response):
    return "\n".join(
        getattr(block, 'text', '')
        for block in (getattr(response, 'content', []) or [])
        if getattr(block, 'type', '') == 'text'
    )

def _show_model_response(label, text, transcript_path=None, response=None):
    usage = getattr(response, 'usage', None)
    usage_summary = {
        key: getattr(usage, key, None)
        for key in ('input_tokens', 'output_tokens', 'cache_read_input_tokens')
    } if usage is not None else None
    if usage_summary is not None:
        usage_summary['stop_reason'] = getattr(response, 'stop_reason', None)
    cache_creation = getattr(usage, 'cache_creation', None) if usage is not None else None
    if cache_creation is not None:
        usage_summary['cache_creation'] = {
            key: getattr(cache_creation, key, None)
            for key in ('ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens')
        }
    print(f"\n===== Stage C {label} raw model response =====\n{text}\n===== end Stage C {label} =====", flush=True)
    print(f"Stage C {label} usage: {json.dumps(usage_summary)}\n", flush=True)
    if transcript_path is not None:
        debug_path = Path(transcript_path).parent / 'model-response-debug.txt'
        try:
            with debug_path.open('a', encoding='utf-8') as stream:
                stream.write(f"===== {label} =====\n{text}\n\n")
                stream.write(f"===== {label} usage =====\n{json.dumps(usage_summary)}\n\n")
        except OSError as exc:
            print(f"Stage C could not save response diagnostics to {debug_path}: {exc}", flush=True)

def _response_block_trace(response):
    blocks = list(getattr(response, 'content', []) or [])
    traced = []
    for block in blocks:
        block_type = str(getattr(block, 'type', 'unknown'))
        if block_type == 'text':
            traced.append({'type': block_type, 'text': str(getattr(block, 'text', ''))})
        elif block_type == 'tool_use':
            traced.append({
                'type': block_type, 'id': getattr(block, 'id', None),
                'name': getattr(block, 'name', None), 'input': getattr(block, 'input', None),
            })
        elif block_type in {'thinking', 'redacted_thinking'}:
            thinking = getattr(block, 'thinking', None)
            traced.append({
                'type': block_type,
                'character_count': len(thinking) if isinstance(thinking, str) else None,
                'content_redacted': True,
            })
        else:
            traced.append({'type': block_type})
    usage = getattr(response, 'usage', None)
    usage_summary = {
        key: getattr(usage, key, None)
        for key in ('input_tokens', 'output_tokens', 'cache_read_input_tokens')
    } if usage is not None else {}
    usage_summary['stop_reason'] = getattr(response, 'stop_reason', None)
    return {
        'block_types': [item['type'] for item in traced],
        'blocks': traced,
        'usage': usage_summary,
    }

def _validate_review_text(text, idea):
    result = _parse_json(text)
    validate_response_schema(result, C_RESPONSE)

    def check_decision():
        if result["decision"] == "restart":
            if result["edits"]:
                raise ValueError("Step C restart must have empty edits")
            if not isinstance(result["restart_feedback"], str) or not result["restart_feedback"].strip():
                raise ValueError("Step C restart requires brief abstract feedback")
        elif result["restart_feedback"] is not None:
            raise ValueError("Step C continue/edit must set restart_feedback to null")

    validate_checks([
        ("$.dependency_audit", lambda: validate_edge_audit(result["dependency_audit"], idea["dependency_graph"])),
        ("$.decision", check_decision),
    ])
    if any(item["verdict"] == "blocked" for item in result["dependency_audit"]) and result["decision"] != "restart":
        raise ValueError("Step C must restart when any dependency edge is unsupported or bypassable")
    if result["decision"] == "restart":
        result["edited_idea"] = None
        result["changes"] = []
        return result

    edited = copy.deepcopy(idea)
    changes = []
    seen = set()
    for edit in result["edits"]:
        field = edit["field"]
        if field in IMMUTABLE_IDEA_FIELDS:
            raise ValueError(f"Step C cannot replace fixed idea field: {field}; restart instead")
        if field not in IDEA_FIELDS or field not in idea:
            raise ValueError(f"Step C replacement must name an existing idea field: {field}")
        if field in seen:
            raise ValueError(f"Step C may replace each idea field only once: {field}")
        if edit["value"] == idea[field]:
            raise ValueError(f"Step C replacement must change the field: {field}")
        seen.add(field)
        edited[field] = copy.deepcopy(edit["value"])
        changes.append({"location": field, "reason": edit["reason"]})
    validate_response_schema(edited, IDEA)
    if result["decision"] == "edit" and not changes:
        raise ValueError("Step C edit requires at least one change")
    result["edited_idea"] = edited
    result["changes"] = changes
    return result

async def review_idea(topic, idea, prior_feedback=None, *, progress=None, transcript_path=None, calibration_version="v1"):
    review_id = uuid.uuid4().hex
    trace_path = Path(transcript_path).parent / 'model-trace.jsonl' if transcript_path is not None else None
    summary_path = Path(transcript_path).parent / 'model-trace-summary.json' if transcript_path is not None else None
    trace_summary = {
        'review_id': review_id, 'status': 'in_progress', 'model_turns': 0,
        'initial_review_turns': 0, 'repair_requests': 0,
        'model_turns_with_tool_calls': 0, 'model_turns_with_thinking_blocks': 0,
        'model_turns_with_visible_text': 0, 'model_turns_reasoning_or_empty': 0,
        'model_tool_use_blocks': 0, 'mcp_tool_calls_started': 0,
        'mcp_tool_calls_succeeded': 0, 'mcp_tool_calls_failed': 0,
        'mcp_tool_calls_by_name': {}, 'mcp_tool_result_bytes': 0,
        'thinking_block_count': 0, 'thinking_character_count': 0,
        'input_tokens': 0, 'output_tokens': 0,
    }

    def record_trace(event):
        item = {'review_id': review_id, **event}
        if item.get('event') == 'model_response':
            trace_summary['model_turns'] += 1
            if item.get('request_kind') == 'initial_review':
                trace_summary['initial_review_turns'] += 1
            elif item.get('request_kind') == 'json_repair':
                trace_summary['repair_requests'] += 1
            classification = item.get('classification')
            if classification == 'tool_call':
                trace_summary['model_turns_with_tool_calls'] += 1
            elif classification == 'final_text':
                trace_summary['model_turns_with_visible_text'] += 1
            else:
                trace_summary['model_turns_reasoning_or_empty'] += 1
            block_types = item.get('block_types', [])
            trace_summary['model_tool_use_blocks'] += block_types.count('tool_use')
            trace_summary['thinking_block_count'] += sum(
                block_type in {'thinking', 'redacted_thinking'} for block_type in block_types
            )
            thinking_blocks = [
                block for block in item.get('blocks', [])
                if block.get('type') in {'thinking', 'redacted_thinking'}
            ]
            if thinking_blocks:
                trace_summary['model_turns_with_thinking_blocks'] += 1
                trace_summary['thinking_character_count'] += sum(
                    block.get('character_count') or 0 for block in thinking_blocks
                )
            usage = item.get('usage', {})
            trace_summary['input_tokens'] += int(usage.get('input_tokens') or 0)
            trace_summary['output_tokens'] += int(usage.get('output_tokens') or 0)
        elif item.get('event') == 'tool_call_started':
            trace_summary['mcp_tool_calls_started'] += 1
            tool_name = str(item.get('tool', 'unknown'))
            by_name = trace_summary['mcp_tool_calls_by_name']
            by_name[tool_name] = by_name.get(tool_name, 0) + 1
        elif item.get('event') == 'tool_call_result':
            if not item.get('is_error'):
                trace_summary['mcp_tool_calls_succeeded'] += 1
            trace_summary['mcp_tool_result_bytes'] += len(str(item.get('output', '')).encode('utf-8'))
        elif item.get('event') == 'tool_call_failed':
            trace_summary['mcp_tool_calls_failed'] += 1
        if trace_path is not None:
            try:
                trace_path.parent.mkdir(parents=True, exist_ok=True)
                with trace_path.open('a', encoding='utf-8') as stream:
                    stream.write(json.dumps(item, ensure_ascii=False, default=str) + '\n')
                summary_path.write_text(json.dumps(trace_summary, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
            except OSError as exc:
                print(f'Stage C could not save model trace: {exc}', flush=True)
        if item.get('event') == 'model_response':
            print(
                f"Stage C {item.get('request_kind')} turn {item.get('model_turn')}: "
                f"{item.get('classification')}; blocks={item.get('block_types')}; "
                f"usage={item.get('usage')}", flush=True,
            )
    prompt = render_editor_prompt(topic, idea, prior_feedback, calibration_version)
    system = (
        f'You are the independent Step C concept editor. Use get_transferable_lessons(query, count) for relevant lessons or get_random_transferable_lessons(count) for exploration. '
        'Apply transferable design lessons only when supported by this idea; do not copy prior tasks. '
        'Each call returns individual lessons, at most 20. Lessons are guidance, not requirements. Follow the concept-review rubric and return JSON only. '
        f'This single review has a ${REVIEW_COST_LIMIT_USD:.2f} spend ceiling and a {REVIEW_TIME_LIMIT_SECONDS // 60}-minute hard deadline. Check budget_status and '
        f'time_remaining when useful. If estimated spend reaches ${REVIEW_URGENT_COST_THRESHOLD_USD:.2f} '
        f'or elapsed time reaches {REVIEW_URGENT_ELAPSED_THRESHOLD_SECONDS // 60} minutes, stop researching and generate the complete valid JSON result immediately. '
        'The host will repeat that instruction in the system message and remove tools at that cutoff. Separately, '
        f'after a model response first takes estimated spend above ${REVIEW_WARNING_COST_THRESHOLD_USD:.4f} or elapsed time above '
        f'{REVIEW_WARNING_ELAPSED_THRESHOLD_SECONDS / 60:g} minutes, '
        'the host will add a warning to the next model input to prepare the answer soon; this warning does not change the tool cutoff.'
    )
    agent_dir = Path(transcript_path).parent / ".stage-c-agent" if transcript_path is not None else Path.cwd() / ".stage-c-agent"
    agent = BoundedAuthoringAgent(
        agent_dir, "stage_c", max_cost_usd=REVIEW_COST_LIMIT_USD,
        timeout_seconds=REVIEW_TIME_LIMIT_SECONDS, max_output_tokens=model_token_limit("C", "idea_review"),
        max_tool_calls=None,
        reasoning_effort="high",
        urgent_after_cost_usd=REVIEW_URGENT_COST_THRESHOLD_USD,
        urgent_after_seconds=REVIEW_URGENT_ELAPSED_THRESHOLD_SECONDS,
        progress=progress,
    )

    def record_model_trace(event):
        event.setdefault("review_id", review_id)
        record_trace(event)

    async def run_initial_review():
        return await agent.run(
            prompt, system, lesson_tool_definitions(), call_lesson_tool_async,
            trace_callback=record_model_trace,
        )

    initial = await asyncio.wait_for(run_initial_review(), timeout=max(0.1, agent.remaining_time()))
    text = str(initial.get("text", ""))
    initial_usage = agent.meter.status()
    usage_view = SimpleNamespace(
        input_tokens=initial_usage.get("input_tokens", 0),
        output_tokens=initial_usage.get("output_tokens", 0),
        cache_read_input_tokens=initial_usage.get("cache_read_tokens", 0),
        cache_creation=None,
    )
    response_view = SimpleNamespace(usage=usage_view, stop_reason=None)
    _show_model_response('initial response', text, transcript_path, response_view)
    repair = None
    try:
        result = _validate_review_text(text, idea)
    except (ValueError, json.JSONDecodeError) as first_error:
        record_trace({
            'event': 'validation_error', 'request_kind': 'initial_review',
            'error_type': type(first_error).__name__, 'error': str(first_error),
        })
        if transcript_path is not None:
            debug_path = Path(transcript_path).parent / 'model-response-debug.txt'
            try:
                with debug_path.open('a', encoding='utf-8') as stream:
                    stream.write(f"===== initial validation error =====\n{type(first_error).__name__}: {first_error}\n\n")
            except OSError as exc:
                print(f"Stage C could not save validation diagnostics to {debug_path}: {exc}", flush=True)
        text, result, repair = await repair_json_output(
            stage="Stage C", origin_result=initial, original_prompt=prompt, invalid_output=text,
            validation_error=validation_error_message(first_error, initial),
            validator=lambda repaired: _validate_review_text(repaired, idea),
            output_dir=agent.output_dir / "json-repair-agent", progress=progress,
            trace_callback=record_model_trace,
        )
        repair_usage = repair.get("glm_accounting", {})
        response_view = SimpleNamespace(
            usage=SimpleNamespace(
                input_tokens=repair_usage.get("input_tokens", 0),
                output_tokens=repair_usage.get("output_tokens", 0),
                cache_read_input_tokens=repair_usage.get("cache_read_tokens", 0),
                cache_creation=None,
            ),
            stop_reason=None,
        )
        _show_model_response('repair response', text, transcript_path, response_view)
    accounting = agent.meter.status()
    usage = SimpleNamespace(
        input_tokens=accounting.get("input_tokens", 0),
        output_tokens=accounting.get("output_tokens", 0),
        cache_read_input_tokens=accounting.get("cache_read_tokens", 0),
        cache_creation=SimpleNamespace(ephemeral_5m_input_tokens=0, ephemeral_1h_input_tokens=0),
    )
    result['model_id'] = MODEL_ID
    result['model_outputs_transcript'] = str((agent.output_dir / 'model-outputs.jsonl').resolve())
    result['model_wire_trace'] = str((agent.output_dir / 'model-wire-trace.jsonl').resolve())
    cache = getattr(usage, 'cache_creation', None)
    result['usage'] = {
        'input_tokens': getattr(usage, 'input_tokens', 0),
        'output_tokens': getattr(usage, 'output_tokens', 0),
        'cache_read_input_tokens': getattr(usage, 'cache_read_input_tokens', 0),
        'cache_creation': {
            'ephemeral_5m_input_tokens': getattr(cache, 'ephemeral_5m_input_tokens', 0),
            'ephemeral_1h_input_tokens': getattr(cache, 'ephemeral_1h_input_tokens', 0),
        },
    }
    result['prompt_sha256'] = hashlib.sha256(render_editor_prompt(topic, idea, prior_feedback).encode('utf-8')).hexdigest()
    result['experience_card_tool_calls'] = [
        call for call in agent.tool_calls
        if call.get("tool") not in {"budget_status", "time_remaining"}
        and not call.get("blocked_by_budget_cutoff")
    ]
    review_runs = [initial] + ([repair] if repair is not None else [])
    result['rate_limit_events'] = [
        event for run in review_runs
        for event in run.get("proxy_rate_limit_events", [])
    ]
    result['glm_accounting'] = accounting
    result['json_repair_agent'] = repair
    result['review_limits'] = {
        "max_cost_usd": REVIEW_COST_LIMIT_USD,
        "time_limit_seconds": REVIEW_TIME_LIMIT_SECONDS,
        "urgent_cost_threshold_usd": REVIEW_URGENT_COST_THRESHOLD_USD,
        "urgent_elapsed_threshold_seconds": REVIEW_URGENT_ELAPSED_THRESHOLD_SECONDS,
        "urgency_events": [
            event for run in review_runs
            for event in run.get("urgency_events", [])
        ],
        "warning_cost_threshold_usd": REVIEW_WARNING_COST_THRESHOLD_USD,
        "warning_elapsed_threshold_seconds": REVIEW_WARNING_ELAPSED_THRESHOLD_SECONDS,
        "warning_events": [
            event for run in review_runs
            for event in run.get("warning_events", [])
        ],
        "elapsed_seconds": round(REVIEW_TIME_LIMIT_SECONDS - agent.remaining_time(), 2),
    }
    trace_summary['status'] = 'completed'
    record_trace({'event': 'stage_c_review_completed'})
    return result
