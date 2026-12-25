import time

from infra.glm_accounting_proxy import GLMAccountingProxy, GLMUsageMeter
from infra.glm_pricing import (
    DEFAULT_CACHED_INPUT_USD_PER_MTOK,
    DEFAULT_INPUT_USD_PER_MTOK,
    DEFAULT_OUTPUT_USD_PER_MTOK,
    GLM_MODEL_ID,
)
from infra.backends.claude.provider_config import GLM_CLAUDE_CODE_MODEL
from infra.glm_adapter import GLMToolAgent, MODEL_ID as STAGE_I_DIRECT_MODEL_ID
from output.run_tracker import estimate_glm_usage_cost
from stages.stage_b import MODEL_ID as STAGE_B_MODEL_ID


def _proxy(meter, **kwargs):
    return GLMAccountingProxy(
        "https://api.example.test", "test-key", meter,
        urgent_after_cost_usd=0.15,
        urgent_after_seconds=1200,
        started_at=time.monotonic(),
        urgent_time_limit_seconds=1800,
        **kwargs,
    )


def test_shared_glm_rates_are_fixed_to_flash_prices(monkeypatch):
    monkeypatch.setenv("GLM_INPUT_USD_PER_MTOK", "1.40")
    monkeypatch.setenv("GLM_CACHED_INPUT_USD_PER_MTOK", "0.26")
    monkeypatch.setenv("GLM_OUTPUT_USD_PER_MTOK", "4.40")

    meter = GLMUsageMeter(max_cost_usd=0.25)

    assert meter.input_rate == DEFAULT_INPUT_USD_PER_MTOK == 0.15
    assert meter.cached_input_rate == DEFAULT_CACHED_INPUT_USD_PER_MTOK == 0.03
    assert meter.output_rate == DEFAULT_OUTPUT_USD_PER_MTOK == 0.50


def test_pipeline_model_config_is_glm_53_flash():
    assert GLM_MODEL_ID == "glm-5.3-flash"
    assert GLM_CLAUDE_CODE_MODEL == GLM_MODEL_ID
    assert STAGE_B_MODEL_ID == GLM_MODEL_ID
    assert STAGE_I_DIRECT_MODEL_ID == GLM_MODEL_ID


def test_direct_solver_meter_uses_flash_model_and_rates(monkeypatch, tmp_path):
    monkeypatch.setenv("GLM_API_KEY", "test-key")
    monkeypatch.setenv("GLM_INPUT_USD_PER_MTOK", "1.40")
    monkeypatch.setenv("GLM_CACHED_INPUT_USD_PER_MTOK", "0.26")
    monkeypatch.setenv("GLM_OUTPUT_USD_PER_MTOK", "4.40")

    agent = GLMToolAgent(tmp_path, sandbox=object())

    assert agent.model == GLM_MODEL_ID
    assert agent.input_rate == 0.15
    assert agent.cached_input_rate == 0.03
    assert agent.output_rate == 0.50


def test_usage_estimates_use_flash_input_output_and_cache_rates():
    usage = {
        "input_tokens": 1_000_000,
        "cache_read_input_tokens": 500_000,
        "cache_creation_input_tokens": 100_000,
        "output_tokens": 1_000_000,
    }

    # 0.5M uncached input + 0.1M cache writes at $0.15/M,
    # 0.5M cache reads at $0.03/M, and 1M output at $0.50/M.
    assert estimate_glm_usage_cost(usage) == 0.605


def test_cost_threshold_triggers_urgent_mode_after_completed_usage():
    meter = GLMUsageMeter(max_cost_usd=0.25)
    meter.add_usage({"input_tokens": 0, "output_tokens": 340_000})

    status = _proxy(meter)._urgency_status()

    assert status is not None
    assert status["reasons"] == ["cost_threshold_reached"]
    assert status["estimated_remaining_usd"] < 0.10


def test_cost_cutoff_waits_for_reported_usage_instead_of_projecting_next_input():
    meter = GLMUsageMeter(max_cost_usd=0.25)
    meter.add_usage({"input_tokens": 0, "output_tokens": 290_000})

    status = _proxy(meter)._urgency_status()

    assert status is None


def test_twenty_minutes_triggers_urgent_mode():
    meter = GLMUsageMeter(max_cost_usd=0.25)
    proxy = _proxy(meter)
    proxy.started_at = time.monotonic() - 1201

    status = proxy._urgency_status()

    assert status is not None
    assert status["reasons"] == ["time_threshold_reached"]
    assert 598 <= status["remaining_seconds"] <= 600


def test_urgent_instruction_removes_all_model_callable_tools_and_reports_remaining():
    payload = {
        "system": [{"type": "text", "text": "Base Stage C instructions"}],
        "tools": [{"name": "get_transferable_lessons"}],
        "tool_choice": "auto",
    }
    status = {
        "reasons": ["cost_threshold_reached", "time_threshold_reached"],
        "estimated_spent_usd": 0.16,
        "budget_usd": 0.25,
        "estimated_remaining_usd": 0.09,
        "elapsed_seconds": 1205,
        "remaining_seconds": 595,
    }

    GLMAccountingProxy._append_urgent_system_instruction(payload, status)

    assert "tools" not in payload
    assert "tool_choice" not in payload
    instruction = payload["system"][-1]["text"]
    assert "URGENT HOST INSTRUCTION" in instruction
    assert "almost out" in instruction
    assert "$0.0900" in instruction
    assert "595 seconds" in instruction


def test_urgent_instruction_names_stage_d_for_novelty_review():
    payload = {"system": "Base Stage D instructions", "tools": [{"name": "reference"}]}
    status = {
        "reasons": ["time_threshold_reached"],
        "estimated_spent_usd": 0.08,
        "budget_usd": 0.25,
        "estimated_remaining_usd": 0.17,
        "elapsed_seconds": 1200,
        "remaining_seconds": 600,
    }

    GLMAccountingProxy._append_urgent_system_instruction(payload, status, phase="stage_d")

    assert "Stage D JSON result" in payload["system"][-1]["text"]
    assert "tools" not in payload

