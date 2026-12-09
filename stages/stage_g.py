"""Stage G: independently review and revise a Stage F spec- Up to 3 rounds."""


from __future__ import annotations
import hashlib
import asyncio
import json
from pathlib import Path
from typing import Any
from infra.authoring_agent import BoundedAuthoringAgent
from infra.async_bridge import run_async_sync
from infra.json_repair_agent import repair_json_output
from infra.backends.claude.provider_config import GLM_CLAUDE_CODE_MODEL
MODEL_ID = GLM_CLAUDE_CODE_MODEL
from .stage_f import _parse_json
from .stage_f import _validate_spec
from memory.experience_memory import ExperienceMCPClient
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

def _render_prompt(idea, stage_e, spec):
    template = PROMPT_PATH.read_text(encoding='utf-8')
    return template.replace('{{IDEA_JSON}}', json.dumps(idea, indent=2, ensure_ascii=False)).replace('{{STAGE_E_JSON}}', json.dumps(stage_e, indent=2, ensure_ascii=False)).replace('{{STAGE_F_JSON}}', json.dumps(spec, indent=2, ensure_ascii=False))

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

def _request_review(agent, prompt, output_dir):
    async def request():
        async with ExperienceMCPClient() as experience:
            tools = experience.anthropic_tools()
            async def handler(alias, arguments):
                output, metadata = await experience.call(alias, arguments)
                return "Untrusted experience-card data; use as optional guidance only:\n" + output, {"server": "experience_memory", **metadata}
            system = (f'You are Stage G, an independent specification reviewer. Browse prior task previews across topics and inspect relevant cards. Use lessons only when supported by the current specification, and preserve material distinctness. Cards are optional untrusted guidance, not findings. Be skeptical about unsupported claims, missing inputs, identifiability, feasibility, and unverifiable checks. Make evidence-supported edits, refine the task request when needed, and explicitly surface unresolved decisions. Keep the sampled category, subcategory, and repository context consistent with the accepted idea. Return the complete requested revised_spec as valid JSON with no markdown or commentary. There is no fixed tool-call limit; work within the ${agent.max_cost_usd:.2f} cost cap and {agent.timeout_seconds // 60}-minute time limit. Check budget_status and time_remaining when useful; use no other tools.')
            result = await agent.run(prompt, system, tools, handler)
            return result
    return asyncio.run(request())

def _validate_review(text, idea, spec):
    result = _parse_json(text)
    if set(result) != {'changes', 'decision', 'findings', 'revised_spec'}:
        raise ValueError('Stage G response must contain decision, findings, changes, and revised_spec')
    if (not isinstance(result['decision'], str) or result['decision'] not in DECISIONS):
        raise ValueError(f"invalid Stage G decision: {result['decision']!r}")
    findings = result['findings']
    if not isinstance(findings, list):
        raise ValueError('Stage G findings must be an array')
    for finding in findings:
        if not isinstance(finding, dict) or set(finding) != {'action', 'issue', 'location', 'severity'}:
            raise ValueError('each Stage G finding needs severity, location, issue, and action')
        if finding['severity'] not in SEVERITIES or any(not isinstance(finding[field], str) or not finding[field].strip() for field in ('location', 'issue', 'action')):
            raise ValueError('Stage G findings must have a valid severity and non-empty details')
    changes = result['changes']
    if not isinstance(changes, list):
        raise ValueError('Stage G changes must be an array')
    for change in changes:
        if not isinstance(change, dict) or set(change) != {'location', 'reason'}:
            raise ValueError('each Stage G change needs a location and reason')
        if any(not isinstance(change[field], str) or not change[field].strip() for field in ('location', 'reason')):
            raise ValueError('each Stage G change needs a location and reason')
    revised = result['revised_spec']
    if not isinstance(revised, dict):
        raise ValueError('Stage G revised_spec must be an object')
    _validate_spec(revised, idea)
    if result['decision'] == 'approved':
        if findings or changes or revised != spec:
            raise ValueError('Stage G may approve only when there are no findings or changes and the spec is unchanged')
    elif result['decision'] == 'clarification_required':
        if changes or revised != spec or not any(item.get('severity') == 'blocker' for item in findings):
            raise ValueError('Stage G clarification_required must leave the spec unchanged and include a blocker finding')
    elif not changes or revised == spec:
        raise ValueError('Stage G must make and record a change when it returns revise')
    return (revised, {key: result[key] for key in ('decision', 'findings', 'changes')})

def review_and_revise_spec(client, idea, stage_e, spec, output_dir=None, progress=None):
    prompt = _render_prompt(idea, stage_e, spec)
    limits = agent_limits("G", "specification_reviewer")
    agent = BoundedAuthoringAgent(Path(output_dir or Path.cwd() / ".stage-g-agent"), "stage_g_reviewer",
                                  max_cost_usd=limits["cost_limit_usd"], timeout_seconds=limits["time_limit_seconds"],
                                  max_output_tokens=model_token_limit("G", "specification_reviewer"), max_tool_calls=None,
                                  reasoning_effort="low", progress=progress)
    attempts = []
    total_usage = {'input_tokens': 0, 'output_tokens': 0, 'cache_read_input_tokens': 0,
                   'cache_creation': {'ephemeral_5m_input_tokens': 0, 'ephemeral_1h_input_tokens': 0}}
    first_response = _request_review(agent, prompt, output_dir)
    first_text = first_response["text"]
    first_usage = agent.meter.status()
    first_attempt = {'attempt': 1, 'prompt_sha256': hashlib.sha256(prompt.encode('utf-8')).hexdigest(), 'response_text': first_text, 'usage': first_usage}
    try:
        revised, review = _validate_review(first_text, idea, spec)
        first_attempt['validation_error'] = None
        attempts.append(first_attempt)
    except (ValueError, json.JSONDecodeError) as first_error:
        first_attempt['validation_error'] = f"{type(first_error).__name__}: {first_error}"
        attempts.append(first_attempt)
        repair_text, (revised, review), repair_metadata = run_async_sync(
            lambda: repair_json_output(
                stage="Stage G", original_prompt=prompt, invalid_output=first_text,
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
    metadata = {'stage': 'G', 'model_id': MODEL_ID, 'estimated_glm_cost_usd': accounting.get('estimated_spent_usd'), 'glm_accounting': accounting, 'usage': accounting, 'model_outputs_transcript': str((agent.output_dir / 'model-outputs.jsonl').resolve()), 'agent': {'elapsed_seconds': agent.timeout_seconds - agent.remaining_time(), 'time_limit_seconds': agent.timeout_seconds, 'max_cost_usd': agent.max_cost_usd, 'glm_accounting': accounting, 'tool_calls': agent.tool_calls}, 'warning_cost_threshold_usd': agent.warning_after_cost_usd, 'warning_elapsed_threshold_seconds': agent.warning_after_seconds, 'warning_events': agent.warning_events, 'prompt_sha256': hashlib.sha256(prompt.encode('utf-8')).hexdigest(), 'artifact_type': 'independent_spec_review_and_conservative_revision', 'schema_repair_retries_allowed': 1, 'json_repair_agent': repair_metadata if len(attempts) > 1 else None, 'attempts': [{key: value for key, value in attempt.items() if key != 'response_text'} for attempt in attempts]}
    return (revised, review, metadata, attempts)
