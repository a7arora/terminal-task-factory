"""Tool-calling GLM solver adapter for Stage I."""
from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timezone
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from infra.backends.sandbox import DockerSandbox
from infra.pipeline_limits import agent_limits, model_token_limit
from .glm_pricing import GLM_MODEL_ID

from .glm_pricing import (
    DEFAULT_CACHED_INPUT_USD_PER_MTOK,
    DEFAULT_INPUT_USD_PER_MTOK,
    DEFAULT_OUTPUT_USD_PER_MTOK,
    estimate_usage_cost_usd,
    openai_cached_input_tokens,
)
from .model_output_logging import record_openai_output
from .trace_viewer import render_safely

MODEL_ID = GLM_MODEL_ID
API_URL = "https://api.z.ai/api/paas/v4/chat/completions"
COMMAND_LIMIT_SECONDS = 10 * 60
_SOLVER_LIMITS = agent_limits("I", "solver")
SOLVER_LIMIT_SECONDS = _SOLVER_LIMITS["time_limit_seconds"]
MAX_OUTPUT_TOKENS = model_token_limit("I", "solver")


def _tool_schemas() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "code_exec",
                "description": "Run one bounded shell command in the isolated task workspace. File changes persist; shell state does not.",
                "parameters": {
                    "type": "object",
                    "properties": {"cmd": {"type": "string", "description": "Shell command to run."}},
                    "required": ["cmd"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "finish",
                "description": "Submit completed deliverable files. Paths must be absolute paths under /workspace/deliverable.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "summary": {"type": "string"},
                        "files": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["summary", "files"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "abandon",
                "description": "Use only when required inputs are missing, a hard dependency is unavailable, or the task is incoherent.",
                "parameters": {
                    "type": "object",
                    "properties": {"reason": {"type": "string"}},
                    "required": ["reason"],
                    "additionalProperties": False,
                },
            },
        },
    ]


class GLMToolAgent:
    def __init__(self, output_dir: Path, sandbox: DockerSandbox, *, timeout_seconds: int | None = None,
                 max_cost_usd: float | None = None,
                 max_api_turns: int | None = None,
                 progress: Callable[[dict[str, Any]], None] | None = None):
        self.output_dir = output_dir
        self.sandbox = sandbox
        self.timeout_seconds = int(SOLVER_LIMIT_SECONDS if timeout_seconds is None else timeout_seconds)
        self.max_cost_usd = float(_SOLVER_LIMITS["cost_limit_usd"] if max_cost_usd is None else max_cost_usd)
        self.input_rate = DEFAULT_INPUT_USD_PER_MTOK
        self.cached_input_rate = DEFAULT_CACHED_INPUT_USD_PER_MTOK
        self.output_rate = DEFAULT_OUTPUT_USD_PER_MTOK
        self.max_api_turns = max_api_turns
        self.api_turns = 0
        self.estimated_cost_usd = 0.0
        self.progress = progress
        self.api_key = os.environ.get("GLM_API_KEY") or os.environ.get("ZAI_API_KEY")
        self.api_url = API_URL
        self.model = MODEL_ID
        if not self.api_key:
            raise RuntimeError("set GLM_API_KEY or ZAI_API_KEY before running Stage I")
        self.calls = 0
        self.transcript: list[dict[str, Any]] = []

    def _request(self, payload: dict[str, Any], remaining: float) -> dict[str, Any]:
        request_id = str(uuid.uuid4())
        started_at_utc = datetime.now(timezone.utc).isoformat()
        started = time.monotonic()
        status = None
        response_data = None
        response_bytes = bytearray()
        error = None
        request = urllib.request.Request(
            self.api_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        timeout = max(1, min(900, int(remaining)))
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = getattr(response, "status", None)
                while True:
                    chunk = response.read(8192)
                    if not chunk:
                        break
                    response_bytes.extend(chunk)
                response_data = json.loads(response_bytes.decode("utf-8"))
                return response_data
        except urllib.error.HTTPError as exc:
            status = exc.code
            error_body = exc.read()
            response_bytes.extend(error_body)
            detail = error_body.decode("utf-8", errors="replace")[-4000:]
            error = f"{type(exc).__name__}: GLM API returned HTTP {exc.code}: {detail}"
            raise RuntimeError(f"GLM API returned HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            error = f"{type(exc).__name__}: {exc.reason}"
            raise RuntimeError(f"GLM API request failed: {exc.reason}") from exc
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            choices = (response_data or {}).get("choices") or []
            choice = choices[0] if choices and isinstance(choices[0], dict) else {}
            message = choice.get("message") or {}
            if not isinstance(message, dict):
                message = {}
            reasoning = message.get("reasoning_content", "")
            content = message.get("content", "")
            if isinstance(content, list):
                content = "\n".join(str(item.get("text", "")) for item in content if isinstance(item, dict))
            record = {
                "request_id": request_id,
                "request_number": self.api_turns + 1,
                "attempt": 1,
                "started_at_utc": started_at_utc,
                "ended_at_utc": datetime.now(timezone.utc).isoformat(),
                "duration_s": round(time.monotonic() - started, 6),
                "http_status": status,
                "is_streaming": False,
                "request": payload,
                "content_block_types": (["reasoning"] if reasoning else []) + (["text"] if content else []) + (["tool_use"] if message.get("tool_calls") else []),
                "thinking_text": reasoning,
                "output_text": content,
                "tool_calls": message.get("tool_calls") or [],
                "stop_reason": choice.get("finish_reason"),
                "received_message_stop": response_data is not None,
                "stream_error": error,
                "final_usage": (response_data or {}).get("usage"),
                "raw_usage_events": [((response_data or {}).get("usage"))] if (response_data or {}).get("usage") else [],
                "partial_response_bytes": response_bytes.decode("utf-8", "replace") if error and response_bytes else None,
            }
            self.output_dir.mkdir(parents=True, exist_ok=True)
            with (self.output_dir / "model-wire-trace.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
                stream.flush()

    def _record_tool(self, name: str, arguments: dict[str, Any], result: dict[str, Any]) -> None:
        self.transcript.append({"type": "tool", "name": name, "arguments": arguments, "result": result})
        self.output_dir.mkdir(parents=True, exist_ok=True)
        with (self.output_dir / "tool-transcript.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(self.transcript[-1], ensure_ascii=False) + "\n")

    def run(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        started = time.monotonic()
        try:
            with self.sandbox:
                result = self._run(system_prompt, user_prompt, started)
        except Exception as exc:
            result = {
                "status": "failed", "model": self.model,
                "started_at_monotonic": started, "elapsed_seconds": time.monotonic() - started,
                "time_limit_seconds": self.timeout_seconds, "tool_calls": self.calls,
                "api_turns": self.api_turns, "estimated_glm_cost_usd": self.estimated_cost_usd,
                "glm_cost_cap_usd": self.max_cost_usd, "finish": None, "abandon_reason": None,
                "error": f"{type(exc).__name__}: {exc}", "sandbox": self.sandbox.session_info,
                "sandbox_stop": self.sandbox.session_stop,
                "transcript": str((self.output_dir / "tool-transcript.json").resolve()),
            }
        finally:
            render_safely(self.output_dir / "model-wire-trace.jsonl")
        result["sandbox"] = self.sandbox.session_info
        result["sandbox_stop"] = self.sandbox.session_stop
        result["model_wire_trace"] = str((self.output_dir / "model-wire-trace.jsonl").resolve())
        return result

    def _run(self, system_prompt: str, user_prompt: str, started: float) -> dict[str, Any]:
        deadline = started + self.timeout_seconds
        history: list[dict[str, Any]] = [{"role": "user", "content": user_prompt}]
        tool_schemas = _tool_schemas()
        finish: dict[str, Any] | None = None
        abandon_reason: str | None = None
        error: str | None = None
        try:
            self.sandbox_result = self.sandbox.session_info
            while self.max_api_turns is None or self.api_turns < self.max_api_turns:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    error = f"GLM solver reached the {self.timeout_seconds}-second wall-clock limit"
                    break
                if self.estimated_cost_usd >= self.max_cost_usd:
                    error = f"GLM solver reached its ${self.max_cost_usd:.2f} reported-spend cap"
                    break
                payload = {
                    "model": self.model,
                    "messages": [{"role": "system", "content": system_prompt}, *history],
                    "tools": tool_schemas,
                    "tool_choice": "auto",
                    "temperature": 1.0,
                    "top_p": 0.95,
                    "max_tokens": MAX_OUTPUT_TOKENS,
                }
                if self.progress:
                    self.progress({"stage": "J/GLM", "state": "working", "message": f"waiting for GLM API response (tool calls so far: {self.calls})"})
                response = self._request(payload, remaining)
                self.api_turns += 1
                usage = response.get("usage") or {}
                input_tokens = usage.get("prompt_tokens")
                output_tokens = usage.get("completion_tokens")
                if not isinstance(input_tokens, int) or not isinstance(output_tokens, int):
                    error = "GLM response omitted token usage; stopped to preserve spend cap"
                    break
                cached_input_tokens = openai_cached_input_tokens(usage, input_tokens)
                uncached_input_tokens = input_tokens - cached_input_tokens
                request_cost = estimate_usage_cost_usd(
                    uncached_input_tokens=uncached_input_tokens,
                    cached_input_tokens=cached_input_tokens,
                    output_tokens=output_tokens,
                    input_rate=self.input_rate,
                    cached_input_rate=self.cached_input_rate,
                    output_rate=self.output_rate,
                )
                self.estimated_cost_usd += request_cost
                choices = response.get("choices") or []
                if not choices:
                    error = "GLM API response contained no choices"
                    break
                message = choices[0].get("message") or {}
                tool_calls = message.get("tool_calls") or []
                output_record = record_openai_output(
                    model=response.get("model", self.model), stage="stage_i_glm_solver",
                    call_index=self.api_turns, message=message, usage=usage,
                    path=self.output_dir / "model-outputs.jsonl",
                    source="zai_chat_completions_api",
                    stop_reason=choices[0].get("finish_reason"),
                )
                assistant_message = {"role": "assistant", "content": message.get("content")}
                if message.get("reasoning_content") is not None:
                    assistant_message["reasoning_content"] = message.get("reasoning_content")
                if tool_calls:
                    assistant_message["tool_calls"] = tool_calls
                history.append(assistant_message)
                self.transcript.append({
                    "type": "model_response",
                    "call_index": self.calls,
                    "content": message.get("content"),
                    "reasoning_content": message.get("reasoning_content", ""),
                    "tool_calls": tool_calls,
                    "output_token_estimate": output_record["output_token_estimate"],
                    "finish_reason": choices[0].get("finish_reason"),
                    "usage": usage,
                    "cached_input_tokens": cached_input_tokens,
                    "uncached_input_tokens": uncached_input_tokens,
                    "estimated_cost_usd": request_cost,
                    "estimated_cumulative_cost_usd": self.estimated_cost_usd,
                })
                for tool_call in tool_calls:
                    self.calls += 1
                    function = tool_call.get("function") or {}
                    name = function.get("name")
                    try:
                        arguments = json.loads(function.get("arguments") or "{}")
                        if not isinstance(arguments, dict):
                            raise ValueError("tool arguments must decode to an object")
                    except (ValueError, json.JSONDecodeError) as exc:
                        arguments = {}
                        result = {"error": f"invalid tool arguments: {exc}"}
                    else:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            result = {"error": f"{self.timeout_seconds}-second wall-clock limit reached before tool execution"}
                        elif name == "code_exec":
                            if self.progress:
                                self.progress({"stage": "J/GLM", "state": "working", "message": f"running GLM shell tool call {self.calls} (maximum 10 minutes)"})
                            result = self.sandbox.execute(str(arguments.get("cmd", "")), int(remaining))
                            if self.progress:
                                self.progress({"stage": "J/GLM", "state": "working", "message": f"shell call {self.calls} returned code {result.get('returncode')}"})
                        elif name == "finish":
                            summary = arguments.get("summary")
                            files = arguments.get("files")
                            if not isinstance(summary, str) or not summary.strip() or not isinstance(files, list) or not files:
                                result = {"error": "finish requires a non-empty summary and at least one file"}
                            else:
                                deliverable_root = (self.sandbox.workspace / "deliverable").resolve()
                                validated: list[str] = []
                                for file_value in files:
                                    if not isinstance(file_value, str) or not Path(file_value).is_absolute():
                                        result = {"error": "finish file paths must be absolute"}
                                        break
                                    file_path = Path(file_value).resolve()
                                    if not file_path.is_relative_to(deliverable_root) or not file_path.is_file():
                                        result = {"error": f"finish path must be an existing file under {deliverable_root}: {file_value}"}
                                        break
                                    validated.append(str(file_path))
                                else:
                                    finish = {"summary": summary, "files": validated}
                                    result = {"accepted": True, **finish}
                        elif name == "abandon":
                            reason = arguments.get("reason")
                            if not isinstance(reason, str) or not reason.strip():
                                result = {"error": "abandon requires a non-empty reason"}
                            else:
                                abandon_reason = reason
                                result = {"accepted": True, "status": "abandoned", "reason": reason}
                        else:
                            result = {"error": f"unknown tool: {name!r}"}
                    self._record_tool(str(name), arguments, result)
                    history.append({
                        "role": "tool",
                        "tool_call_id": tool_call.get("id", f"call-{self.calls}"),
                        "content": json.dumps(result, ensure_ascii=False),
                    })
                    if finish is not None or abandon_reason is not None:
                        break
                if finish is not None or abandon_reason is not None:
                    break
                if not tool_calls:
                    error = "GLM returned without using finish or abandon"
                    break
            else:
                error = f"GLM exceeded the {self.max_api_turns} API-turn limit"
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        finally:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            (self.output_dir / "tool-transcript.json").write_text(
                json.dumps(self.transcript, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
        completed = time.monotonic()
        return {
            "status": "solved" if finish else "abandoned" if abandon_reason else "failed",
            "model": self.model,
            "started_at_monotonic": started,
            "elapsed_seconds": completed - started,
            "time_limit_seconds": self.timeout_seconds,
            "tool_calls": self.calls,
            "api_turns": self.api_turns,
            "estimated_glm_cost_usd": self.estimated_cost_usd,
            "glm_cost_cap_usd": self.max_cost_usd,
            "glm_cost_rates_usd_per_million_tokens": {
                "input": self.input_rate,
                "cached_input": self.cached_input_rate,
                "output": self.output_rate,
            },
            "finish": finish,
            "abandon_reason": abandon_reason,
            "error": error,
            "sandbox": getattr(self, "sandbox_result", None),
            "sandbox_stop": None,
            "transcript": str((self.output_dir / "tool-transcript.json").resolve()),
            "model_outputs_transcript": str((self.output_dir / "model-outputs.jsonl").resolve()),
            "model_wire_trace": str((self.output_dir / "model-wire-trace.jsonl").resolve()),
        }
