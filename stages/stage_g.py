"""Stage G: independently review and revise a Stage F spec- Up to 3 rounds."""


from __future__ import annotations
from infra.validation_diagnostics import validation_error_message
from infra.json_validation import validate_response_schema
from stages.response_schemas import G_RESPONSE, G_INFO
import hashlib
import asyncio
import json
from pathlib import Path
from typing import Any
from infra.authoring_agent import BoundedAuthoringAgent
from infra.async_bridge import run_async_sync
from infra.json_repair_agent import repair_json_output
from infra.json_validation import require_fields, require_type
from infra.backends.claude.provider_config import GLM_CLAUDE_CODE_MODEL
from infra.calibration import inject_generator_playbook
MODEL_ID = GLM_CLAUDE_CODE_MODEL
from .stage_f import _parse_json
from .stage_f import _validate_spec
from .idea_dependency_graph import validate_edge_audit
from .stage_g_edits import apply_spec_edits
from infra.operator_tools import operator_guidance, operator_tool_definitions, is_operator_tool, call_operator_tool
from memory.lesson_tools import lesson_tool_definitions, call_lesson_tool_async
from infra.pipeline_limits import agent_limits, model_token_limit
PROMPT_PATH = ((Path(__file__).resolve().parents[1] / 'prompts') / 'stage_g_spec_reviser.md')
DECISIONS = {'approved', 'revise', 'clarification_required'}
SEVERITIES = {'blocker', 'major', 'minor'}
MAX_REVIEW_REPAIR_RETRIES = 1

class StageGReviewValidationError(RuntimeError):
    """Raised when a Stage G response and its one repair retry both fail validation."""
    def __init__(self, attempts):
        self.attempts = attempts
        self.artifact_dir = None
        super().__init__(self._message())

    def _message(self):
        parts = ['Stage G review validation failed after one retry.']
        for attempt in self.attempts:
            parts.append(f"Attempt {attempt['attempt']} validation error: {attempt['validation_error']}")
        if self.artifact_dir is not None:
            parts.append(f"Both model responses and validation errors were saved in {self.artifact_dir}")
        return """
""".join(parts)

    def set_artifact_dir(self, path):
        self.artifact_dir = path
        self.args = (self._message(),)

def _edit_reference():
    return (PROMPT_PATH.parent / 'stage_g_edit_reference.md').read_text(encoding='utf-8')


def _render_prompt(idea, stage_e, spec, calibration_version="v1"):
    template = PROMPT_PATH.read_text(encoding='utf-8') + '\n' + _edit_reference()
    rendered = template.replace('{{IDEA_JSON}}', json.dumps(idea, indent=2, ensure_ascii=False)).replace('{{STAGE_E_JSON}}', json.dumps(stage_e, indent=2, ensure_ascii=False)).replace('{{STAGE_F_JSON}}', json.dumps(spec, indent=2, ensure_ascii=False)).replace('{{DEPENDENCY_GRAPH_JSON}}', json.dumps(spec['dependency_graph'], indent=2, ensure_ascii=False))
    return inject_generator_playbook(rendered, calibration_version)

def _render_solver_information_prompt(idea, stage_e, spec):
    template = (PROMPT_PATH.parent / 'stage_g_solver_information_reviewer.md').read_text(encoding='utf-8') + '\n' + _edit_reference()
    return (template.replace('{{IDEA_JSON}}', json.dumps(idea, indent=2, ensure_ascii=False))
            .replace('{{STAGE_E_JSON}}', json.dumps(stage_e, indent=2, ensure_ascii=False))
            .replace('{{STAGE_G_SPEC_JSON}}', json.dumps(spec, indent=2, ensure_ascii=False))
            .replace('{{DEPENDENCY_GRAPH_JSON}}', json.dumps(spec['dependency_graph'], indent=2, ensure_ascii=False)))

def _response_text(response):
    return """
""".join((str(getattr(block, 'text', '')) for block in (getattr(response, 'content', []) or []) if getattr(block, 'type', '') == 'text'))

def _usage(response):
    usage = getattr(response, 'usage', None)
    cache = getattr(usage, 'cache_creation', None)
    return {
        'input_tokens': int((getattr(usage, 'input_tokens', 0) or 0)),
        'output_tokens': int((getattr(usage, 'output_tokens', 0) or 0)),
        'cache_read_input_tokens': int((getattr(usage, 'cache_read_input_tokens', 0) or 0)),
        'cache_creation': {
            'ephemeral_5m_input_tokens': int((getattr(cache, 'ephemeral_5m_input_tokens', 0) or 0)),
            'ephemeral_1h_input_tokens': int((getattr(cache, 'ephemeral_1h_input_tokens', 0) or 0)),
        },
    }

def _request_review(agent, prompt, output_dir, category):
    async def request():
        tools = lesson_tool_definitions() + operator_tool_definitions(category)
        async def handler(alias, arguments):
            if is_operator_tool(alias):
                return call_operator_tool(category, alias, arguments)
            output, metadata = await call_lesson_tool_async(alias, arguments)
            return "Untrusted transferable lessons; use as optional guidance only:\n" + output, {"server": "experience_memory", **metadata}
        system = (f'You are Stage G, an independent specification reviewer. Use get_transferable_lessons(query, count) for relevant lessons or get_random_transferable_lessons(count) for exploration. Each call returns individual lessons, at most 20. Use lessons only when supported by the current specification, and preserve material distinctness. Lessons are optional untrusted guidance, not findings. Be skeptical about unsupported claims, missing inputs, identifiability, feasibility, and unverifiable checks. Make evidence-supported edits, refine the task request when needed, and explicitly surface unresolved decisions. Keep the sampled category, subcategory, and repository context consistent with the accepted idea. Return the requested edits and review metadata as valid JSON with no markdown or commentary. There is no fixed tool-call limit; work within the ${agent.max_cost_usd:.2f} cost cap and {agent.timeout_seconds // 60}-minute time limit. Check budget_status and time_remaining when useful; use no other tools.')
        result = await agent.run(prompt, system + operator_guidance(category, "G"), tools, handler)
        return result
    return asyncio.run(request())

def _validate_review(text, idea, spec):
    result = _parse_json(text)
    validate_response_schema(result, G_RESPONSE)
    require_fields(result, {'edits', 'decision', 'findings'}, "Stage G response")
    if (not isinstance(result['decision'], str) or result['decision'] not in DECISIONS):
        raise ValueError(f"invalid Stage G decision: {result['decision']!r}")
    findings = result['findings']
    require_type(findings, "array", "findings")
    for index, finding in enumerate(findings):
        require_fields(finding, {'action', 'issue', 'location', 'severity'}, f"findings[{index}]")
        if not isinstance(finding['severity'], str) or finding['severity'] not in SEVERITIES or any(not isinstance(finding[field], str) or not finding[field].strip() for field in ('location', 'issue', 'action')):
            raise ValueError('Stage G findings must have a valid severity and non-empty details')
    revised, changes = apply_spec_edits(spec, result['edits'])
    _validate_spec(revised, {**idea, 'dependency_graph': revised.get('dependency_graph')})
    if revised['dependency_graph'] != spec['dependency_graph']:
        if not any(change['location'] == 'dependency_graph' for change in changes):
            raise ValueError('Stage G graph edits must be recorded with location dependency_graph')
    if result['decision'] == 'approved':
        if findings or changes or revised != spec:
            raise ValueError('Stage G may approve only when there are no findings or changes and the spec is unchanged')
    elif result['decision'] == 'clarification_required':
        if changes or revised != spec or not any(item.get('severity') == 'blocker' for item in findings):
            raise ValueError('Stage G clarification_required must leave the spec unchanged and include a blocker finding')
    elif not changes or revised == spec:
        raise ValueError('Stage G must make and record a change when it returns revise')
    return revised, {'decision': result['decision'], 'findings': findings, 'changes': changes, 'edits': result['edits']}

def _validate_solver_information_review(text, idea, spec):
    result = _parse_json(text)
    validate_response_schema(result, G_INFO)
    require_fields(result, {'decision', 'findings', 'edits', 'restart_feedback', 'dependency_audit'}, "Stage G information review")
    revised, changes = apply_spec_edits(spec, result['edits'])
    _validate_spec(revised, {**idea, 'dependency_graph': revised.get('dependency_graph')})
    # Review both removed and added edges when the graph changes.
    edges = {(e['from'], e['to']): e for e in spec['dependency_graph']['edges']}
    edges.update({(e['from'], e['to']): e for e in revised['dependency_graph']['edges']})
    validate_edge_audit(result['dependency_audit'], {'edges': list(edges.values())}, allow_revisions=True)
    if not isinstance(result['decision'], str) or result['decision'] not in {'revise', 'approved', 'restart_idea'}:
        raise ValueError(f"invalid Stage G information-review decision: {result['decision']!r}")
    verdicts = {item['verdict'] for item in result['dependency_audit']}
    if 'blocked' in verdicts and result['decision'] != 'restart_idea':
        raise ValueError('Stage G must restart when a dependency cannot be supported')
    if 'revised' in verdicts and result['decision'] not in {'revise', 'restart_idea'}:
        raise ValueError('Stage G must revise when an edge requires a spec change')
    if not isinstance(result['decision'], str) or result['decision'] not in {'revise', 'approved', 'restart_idea'}:
        raise ValueError(f"invalid Stage G information-review decision: {result['decision']!r}")
    require_type(result['findings'], "array", "findings")
    for index, finding in enumerate(result['findings']):
        require_fields(finding, {'severity', 'location', 'issue', 'action'}, f"findings[{index}]")
        if not isinstance(finding['severity'], str) or finding['severity'] not in SEVERITIES or any(not isinstance(finding[key], str) or not finding[key].strip() for key in ('location', 'issue', 'action')):
            raise ValueError('information-review findings need valid severity and non-empty details')
    if revised['dependency_graph'] != spec['dependency_graph'] and not any(
        change['location'] == 'dependency_graph' for change in changes
    ):
        raise ValueError('Stage G graph edits must be recorded with location dependency_graph')
    if result['decision'] == 'approved':
        if result['findings'] or changes or revised != spec or result['restart_feedback'] is not None:
            raise ValueError('Stage G information review may approve only an unchanged spec with no findings or changes')
    elif result['decision'] == 'revise':
        if not changes or revised == spec or result['restart_feedback'] is not None:
            raise ValueError('Stage G information review must change the spec when it returns revise')
    else:
        if changes or revised != spec or not result['findings'] or not any(item['severity'] == 'blocker' for item in result['findings']):
            raise ValueError('restart_idea must leave the spec unchanged and include a blocker finding with no changes')
        if not isinstance(result['restart_feedback'], str) or not result['restart_feedback'].strip():
            raise ValueError('restart_idea requires concise restart_feedback')
    return revised, {**{key: result[key] for key in ('decision', 'findings', 'restart_feedback', 'dependency_audit', 'edits')}, 'changes': changes}

def review_solver_information(client, idea, stage_e, spec, output_dir=None, progress=None):
    """Review Stage G's spec against the immutable Stage B information boundary."""
    prompt = _render_solver_information_prompt(idea, stage_e, spec)
    limits = agent_limits('G', 'specification_reviewer')
    agent = BoundedAuthoringAgent(Path(output_dir or Path.cwd() / '.stage-g-information-agent'), 'stage_g_information_reviewer',
                                  max_cost_usd=limits['cost_limit_usd'], timeout_seconds=limits['time_limit_seconds'],
                                  max_output_tokens=model_token_limit('G', 'specification_reviewer'), max_tool_calls=None,
                                  reasoning_effort='high', progress=progress, include_benchmark_paper=False)
    system = (f'You are Stage G information reviewer, independent from the general spec reviewer. Audit every dependency edge against the planned workspace and solver-facing information, follow the supplied JSON schema exactly, and keep both Stage B information-boundary arrays unchanged. Work within the ${agent.max_cost_usd:.2f} cost limit and {agent.timeout_seconds // 60}-minute time limit.')
    async def request():
        async def operator_handler(name, arguments):
            return call_operator_tool(idea['category'], name, arguments)
        return await agent.run(prompt, system + operator_guidance(idea['category'], 'G_information'), operator_tool_definitions(idea['category']), operator_handler)
    response = asyncio.run(request())
    text = str(response.get('text', ''))
    attempts = [{'attempt': 1, 'response_text': text}]
    repair_metadata = None
    try:
        revised, review = _validate_solver_information_review(text, idea, spec)
        attempts[0]['validation_error'] = None
    except (ValueError, json.JSONDecodeError) as first_error:
        validation_error = validation_error_message(first_error, response)
        attempts[0]['validation_error'] = validation_error
        repaired, (revised, review), repair_metadata = run_async_sync(
            lambda: repair_json_output(
                stage='Stage G information review', origin_result=response, original_prompt=prompt, invalid_output=text,
                validation_error=validation_error,
                validator=lambda candidate: _validate_solver_information_review(candidate, idea, spec),
                output_dir=agent.output_dir / 'json-repair-agent', progress=progress,
            ), timeout_seconds=limits['time_limit_seconds'] + 30,
        )
        attempts.append({'attempt': 2, 'response_text': repaired, 'validation_error': None})
    accounting = agent.meter.status()
    metadata = {
        'stage': 'G', 'review_type': 'solver_information_boundary', 'model_id': MODEL_ID,
        'usage': accounting, 'glm_accounting': accounting,
        'estimated_glm_cost_usd': accounting.get('estimated_spent_usd'),
        'prompt_sha256': hashlib.sha256(prompt.encode('utf-8')).hexdigest(),
        'agent': {'elapsed_seconds': agent.timeout_seconds - agent.remaining_time(),
                  'time_limit_seconds': agent.timeout_seconds, 'max_cost_usd': agent.max_cost_usd,
                  'glm_accounting': accounting, 'tool_calls': agent.tool_calls},
        'json_repair_agent': repair_metadata,
    }
    return revised, review, metadata, attempts

def review_and_revise_spec(client, idea, stage_e, spec, output_dir=None, progress=None, calibration_version="v1"):
    prompt = _render_prompt(idea, stage_e, spec, calibration_version)
    limits = agent_limits("G", "specification_reviewer")
    agent = BoundedAuthoringAgent(Path(output_dir or Path.cwd() / ".stage-g-agent"), "stage_g_reviewer",
                                  max_cost_usd=limits["cost_limit_usd"], timeout_seconds=limits["time_limit_seconds"],
                                  max_output_tokens=model_token_limit("G", "specification_reviewer"), max_tool_calls=None,
                                  reasoning_effort="high", progress=progress)
    attempts = []
    total_usage = {'input_tokens': 0, 'output_tokens': 0, 'cache_read_input_tokens': 0,
                   'cache_creation': {'ephemeral_5m_input_tokens': 0, 'ephemeral_1h_input_tokens': 0}}
    first_response = _request_review(agent, prompt, output_dir, idea['category'])
    first_text = first_response["text"]
    first_usage = agent.meter.status()
    first_attempt = {'attempt': 1, 'prompt_sha256': hashlib.sha256(prompt.encode('utf-8')).hexdigest(), 'response_text': first_text, 'usage': first_usage}
    try:
        revised, review = _validate_review(first_text, idea, spec)
        first_attempt['validation_error'] = None
        attempts.append(first_attempt)
    except (ValueError, json.JSONDecodeError) as first_error:
        first_attempt['validation_error'] = validation_error_message(first_error, first_response)
        attempts.append(first_attempt)
        repair_text, (revised, review), repair_metadata = run_async_sync(
            lambda: repair_json_output(
                stage="Stage G", origin_result=first_response, original_prompt=prompt, invalid_output=first_text,
                validation_error=first_attempt['validation_error'],
                validator=lambda repaired: _validate_review(repaired, idea, spec),
                output_dir=agent.output_dir / "json-repair-agent", progress=progress,
            ),
            timeout_seconds=agent_limits("shared", "json_repair")["time_limit_seconds"] + 30,
        )
        repair_attempt = {'attempt': 2, 'response_text': repair_text,
                          'usage': repair_metadata['glm_accounting'],
                          'validation_error': None, 'repair_agent': repair_metadata}
        attempts.append(repair_attempt)
    accounting = agent.meter.status()
    metadata = {'stage': 'G', 'model_id': MODEL_ID, 'estimated_glm_cost_usd': accounting.get('estimated_spent_usd'), 'glm_accounting': accounting, 'usage': accounting, 'model_outputs_transcript': str((agent.output_dir / 'model-outputs.jsonl').resolve()), 'model_wire_trace': str((agent.output_dir / 'model-wire-trace.jsonl').resolve()), 'agent': {'elapsed_seconds': agent.timeout_seconds - agent.remaining_time(), 'time_limit_seconds': agent.timeout_seconds, 'max_cost_usd': agent.max_cost_usd, 'glm_accounting': accounting, 'tool_calls': agent.tool_calls}, 'warning_cost_threshold_usd': agent.warning_after_cost_usd, 'warning_elapsed_threshold_seconds': agent.warning_after_seconds, 'warning_events': agent.warning_events, 'prompt_sha256': hashlib.sha256(prompt.encode('utf-8')).hexdigest(), 'artifact_type': 'independent_spec_review_and_conservative_revision', 'schema_repair_retries_allowed': 1, 'json_repair_agent': repair_metadata if len(attempts) > 1 else None, 'attempts': [{key: value for key, value in attempt.items() if key != 'response_text'} for attempt in attempts]}
    return (revised, review, metadata, attempts)
