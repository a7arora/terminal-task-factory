"""Local Anthropic-compatible forwarder that meters Z.ai response usage."""
from __future__ import annotations

import errno
import http.client
import json
import os
import socket
import ssl
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .agent_timer import AgentTimer
from .trace_viewer import render_safely
from .zai_rate_limit import (
    RETRY_DELAYS_SECONDS,
    RETRYABLE_UPSTREAM_STATUSES,
    is_retryable_rate_limit,
    is_retryable_upstream_error,
    parse_error_code,
    retry_after_seconds,
)

from .glm_pricing import (
    DEFAULT_CACHED_INPUT_USD_PER_MTOK,
    DEFAULT_INPUT_USD_PER_MTOK,
    DEFAULT_OUTPUT_USD_PER_MTOK,
    estimate_usage_cost_usd,
)


class _SSETraceState:
    """Incrementally parse a response's SSE frames without changing its bytes."""

    def __init__(self, proxy: "GLMAccountingProxy", request_number: int):
        self.proxy = proxy
        self.request_number = request_number
        self.buffer = bytearray()
        self.content_block_types: list[str] = []
        self.blocks: dict[int, dict] = {}
        self.active_block_index: int | None = None
        self.thinking_chunks: list[str] = []
        self.text_chunks: list[str] = []
        self.stop_reason = None
        self.received_message_stop = False
        self.latest_usage: dict | None = None
        self.raw_usage_events: list[dict] = []

    def feed(self, chunk: bytes, *, final: bool = False) -> None:
        self.buffer.extend(chunk)
        while True:
            match = _find_sse_boundary(self.buffer)
            if match is None:
                break
            index, width = match
            frame = bytes(self.buffer[:index])
            del self.buffer[:index + width]
            if frame:
                self._parse_frame(frame)
        if final and self.buffer:
            self._parse_frame(bytes(self.buffer))
            self.buffer.clear()

    def _parse_frame(self, frame: bytes) -> None:
        event_type = ""
        data_lines = []
        for line in frame.replace(b"\r\n", b"\n").split(b"\n"):
            if line.startswith(b"event:"):
                event_type = line[6:].strip().decode("utf-8", "replace")
            elif line.startswith(b"data:"):
                data_lines.append(line[5:].lstrip())
        if not data_lines:
            return
        raw_data = b"\n".join(data_lines)
        try:
            data = json.loads(raw_data)
        except (ValueError, TypeError):
            data = raw_data.decode("utf-8", "replace")
        if self.proxy.on_stream_event is not None:
            self.proxy.on_stream_event(self.request_number, event_type or "message", data)
        if not isinstance(data, dict):
            return
        if event_type == "content_block_start":
            block = data.get("content_block") or {}
            index = data.get("index")
            if isinstance(index, int):
                self.active_block_index = index
                self.blocks[index] = block if isinstance(block, dict) else {}
            kind = str(block.get("type", "unknown")) if isinstance(block, dict) else "unknown"
            self.content_block_types.append(kind)
        elif event_type == "content_block_delta":
            index = data.get("index")
            delta = data.get("delta") or {}
            if isinstance(index, int):
                self.active_block_index = index
            if isinstance(delta, dict):
                kind = delta.get("type")
                if kind == "thinking_delta" and isinstance(delta.get("thinking"), str):
                    self.thinking_chunks.append(delta["thinking"])
                elif kind == "text_delta" and isinstance(delta.get("text"), str):
                    self.text_chunks.append(delta["text"])
                elif kind == "input_json_delta" and isinstance(index, int):
                    block = self.blocks.setdefault(index, {})
                    block["_input_json_chunks"] = block.get("_input_json_chunks", "") + str(delta.get("partial_json", ""))
        elif event_type == "message_delta":
            delta = data.get("delta") or {}
            if isinstance(delta, dict) and "stop_reason" in delta:
                self.stop_reason = delta.get("stop_reason")
            usage = data.get("usage")
            if isinstance(usage, dict):
                self.latest_usage = dict(usage)
                self.raw_usage_events.append(dict(usage))
        elif event_type == "message_stop":
            self.received_message_stop = True

    def tool_calls(self) -> list[dict]:
        calls = []
        for index in sorted(self.blocks):
            block = self.blocks[index]
            if block.get("type") == "tool_use":
                calls.append({
                    "id": block.get("id"), "name": block.get("name"),
                    "input_json": block.get("_input_json_chunks", ""),
                })
        return calls


def _find_sse_boundary(buffer: bytearray) -> tuple[int, int] | None:
    candidates = []
    for marker in (b"\n\n", b"\r\n\r\n"):
        index = buffer.find(marker)
        if index >= 0:
            candidates.append((index, len(marker)))
    return min(candidates) if candidates else None


class GLMUsageMeter:
    """Accumulate Z.ai token usage and estimated pay-as-you-go spend."""

    def __init__(self, *, max_cost_usd: float | None = None, phase: str = "generation"):
        self.max_cost_usd = max_cost_usd
        self.input_rate = DEFAULT_INPUT_USD_PER_MTOK
        self.cached_input_rate = DEFAULT_CACHED_INPUT_USD_PER_MTOK
        self.output_rate = DEFAULT_OUTPUT_USD_PER_MTOK
        self._lock = threading.Lock()
        self.phase = phase
        self.completed_phases: list[dict] = []
        self.input_tokens = self.output_tokens = self.cache_read_tokens = self.cache_write_tokens = 0
        self.responses_with_usage = 0
        self.responses_without_usage = 0
        self.responses_assumed_usage = 0
        self.assumed_usage_cost_usd = 0.0
        self.pending_usage_recovery_waits = 0
        self.on_usage = None

    def add_usage(self, usage: dict) -> None:
        inp = usage.get("input_tokens")
        out = usage.get("output_tokens")
        if not isinstance(inp, int) or isinstance(inp, bool) or not isinstance(out, int) or isinstance(out, bool):
            self.mark_missing_usage()
            return
        cache_read = usage.get("cache_read_input_tokens", 0)
        cache_write = usage.get("cache_creation_input_tokens", 0)
        if not isinstance(cache_read, int) or isinstance(cache_read, bool):
            cache_read = 0
        if not isinstance(cache_write, int) or isinstance(cache_write, bool):
            cache_write = 0
        with self._lock:
            self.input_tokens += inp
            self.output_tokens += out
            self.cache_read_tokens += cache_read
            self.cache_write_tokens += cache_write
            self.responses_with_usage += 1
            total_input = self.input_tokens + self.cache_read_tokens + self.cache_write_tokens
            spent = estimate_usage_cost_usd(
                uncached_input_tokens=self.input_tokens,
                cached_input_tokens=self.cache_read_tokens,
                cache_write_tokens=self.cache_write_tokens,
                output_tokens=self.output_tokens,
                input_rate=self.input_rate,
                cached_input_rate=self.cached_input_rate,
                output_rate=self.output_rate,
            ) + self.assumed_usage_cost_usd
            current_cost = estimate_usage_cost_usd(
                uncached_input_tokens=inp,
                cached_input_tokens=cache_read,
                cache_write_tokens=cache_write,
                output_tokens=out,
                input_rate=self.input_rate,
                cached_input_rate=self.cached_input_rate,
                output_rate=self.output_rate,
            )
            record = {
                "usage": dict(usage),
                "response_estimated_cost_usd": current_cost,
                "response_cost_breakdown_usd": {
                    "uncached_input": inp * self.input_rate / 1_000_000,
                    "cached_input": cache_read * self.cached_input_rate / 1_000_000,
                    "cache_write_input": cache_write * self.input_rate / 1_000_000,
                    "output": out * self.output_rate / 1_000_000,
                },
                "cumulative_estimated_spend_usd": spent,
                "estimated_remaining_usd": None if self.max_cost_usd is None else max(0.0, self.max_cost_usd - spent),
                "responses_with_usage": self.responses_with_usage,
                "assumed_usage_cost_usd": self.assumed_usage_cost_usd,
                "model": usage.get("model"),
            }
        if self.on_usage is not None:
            self.on_usage(record)

    def mark_missing_usage(self) -> None:
        with self._lock:
            self.responses_without_usage += 1
            self.responses_assumed_usage += 1
            self.assumed_usage_cost_usd += 0.005
            self.pending_usage_recovery_waits += 1

    def consume_usage_recovery_waits(self) -> int:
        with self._lock:
            pending = self.pending_usage_recovery_waits
            self.pending_usage_recovery_waits = 0
            return pending

    def _status_locked(self) -> dict:
        total_input = self.input_tokens + self.cache_read_tokens + self.cache_write_tokens
        unresolved_missing_usage = self.responses_without_usage - self.responses_assumed_usage
        if unresolved_missing_usage > 0:
            spent = None
        else:
            spent = estimate_usage_cost_usd(
                uncached_input_tokens=self.input_tokens,
                cached_input_tokens=self.cache_read_tokens,
                cache_write_tokens=self.cache_write_tokens,
                output_tokens=self.output_tokens,
                input_rate=self.input_rate,
                cached_input_rate=self.cached_input_rate,
                output_rate=self.output_rate,
            )
            spent += self.assumed_usage_cost_usd
        return {
            "phase": self.phase,
            "estimated_spent_usd": spent,
            "estimated_remaining_usd": None if spent is None or self.max_cost_usd is None else max(0.0, self.max_cost_usd - spent),
            "budget_usd": self.max_cost_usd,
            "input_tokens": self.input_tokens,
            "total_input_tokens": total_input,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "cost_breakdown_usd": {
                "uncached_input": self.input_tokens * self.input_rate / 1_000_000,
                "cached_input": self.cache_read_tokens * self.cached_input_rate / 1_000_000,
                "cache_write_input": self.cache_write_tokens * self.input_rate / 1_000_000,
                "assumed_missing_usage": self.assumed_usage_cost_usd,
                "output": self.output_tokens * self.output_rate / 1_000_000,
            },
            "rates_usd_per_million_tokens": {
                "input": self.input_rate,
                "cached_input": self.cached_input_rate,
                "output": self.output_rate,
            },
            "responses_with_usage": self.responses_with_usage,
            "responses_without_usage": self.responses_without_usage,
            "responses_assumed_usage": self.responses_assumed_usage,
            "unresolved_missing_usage_responses": max(0, unresolved_missing_usage),
            "assumed_usage_cost_usd": self.assumed_usage_cost_usd,
            "tracking": "Z.ai final response usage plus fixed assumptions for missing-usage responses; cache reads use the cached-input rate, cache writes use the regular input rate",
        }

    def start_new_phase(self, phase: str, max_cost_usd: float) -> dict:
        """Snapshot the current spend bucket and start a separately capped one."""
        if not phase.strip() or max_cost_usd <= 0:
            raise ValueError("phase must be named and its cost budget must be positive")
        with self._lock:
            previous = self._status_locked()
            self.completed_phases.append(previous)
            self.phase = phase
            self.max_cost_usd = max_cost_usd
            self.input_tokens = self.output_tokens = self.cache_read_tokens = self.cache_write_tokens = 0
            self.responses_with_usage = 0
            self.responses_without_usage = 0
            self.responses_assumed_usage = 0
            self.assumed_usage_cost_usd = 0.0
            self.pending_usage_recovery_waits = 0
            return previous

    def status(self) -> dict:
        with self._lock:
            current = self._status_locked()
            current["completed_phases"] = list(self.completed_phases)
            phase_costs = [item["estimated_spent_usd"] for item in self.completed_phases]
            current_spend = current["estimated_spent_usd"]
            if (current_spend is None and not self.responses_with_usage and not self.responses_without_usage):
                current_spend = 0.0
            if current_spend is not None:
                phase_costs.append(current_spend)
            current["total_estimated_spend_usd"] = (
                sum(phase_costs)
                if len(phase_costs) == len(self.completed_phases) + 1
                else None
            )
            return current


class GLMAccountingProxy:
    """Forward a Claude Code session through localhost and meter final SSE usage."""

    MAX_UPSTREAM_429_RETRIES = len(RETRY_DELAYS_SECONDS)

    def __init__(self, upstream_base_url: str, api_key: str, meter: GLMUsageMeter,
                 *, request_deadline_seconds: int | None = None,
                 agent_timer: AgentTimer | None = None,
                 urgent_after_cost_usd: float | None = None,
                 urgent_after_seconds: float | None = None,
                 started_at: float | None = None,
                 urgent_time_limit_seconds: float | None = None,
                 warning_after_cost_usd: float | None = None,
                 warning_after_seconds: float | None = None,
                 warning_time_limit_seconds: float | None = None,
                 warning_reasons_sent: set[str] | None = None,
                 reasoning_effort: str | None = None,
                 trace_path: str | os.PathLike | None = None):
        self.upstream = urlsplit(upstream_base_url)
        if self.upstream.scheme != "https" or not self.upstream.hostname:
            raise ValueError("GLM upstream must be an https URL")
        self.api_key = api_key
        self.meter = meter
        self.request_deadline_seconds = request_deadline_seconds
        self.agent_timer = agent_timer
        self.urgent_after_cost_usd = urgent_after_cost_usd
        self.urgent_after_seconds = urgent_after_seconds
        self.started_at = started_at
        self.urgent_time_limit_seconds = urgent_time_limit_seconds
        self.warning_after_cost_usd = warning_after_cost_usd
        self.warning_after_seconds = warning_after_seconds
        self.warning_time_limit_seconds = warning_time_limit_seconds
        if reasoning_effort is not None and reasoning_effort not in {"low", "medium", "high", "max"}:
            raise ValueError("reasoning_effort must be low, medium, high, or max")
        self.reasoning_effort = reasoning_effort
        configured_trace_path = trace_path or os.environ.get("TASKFORGE_GLM_WIRE_TRACE_PATH")
        self.trace_path = os.fspath(configured_trace_path) if configured_trace_path else None
        self._trace_lock = threading.Lock()
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.on_request = None
        self.on_stream_event = None
        self.on_client_disconnect = None
        self._request_counter_lock = threading.Lock()
        self._request_counter = 0
        self._rate_limit_lock = threading.Lock()
        self.rate_limit_events: list[dict] = []
        self.upstream_retry_events: list[dict] = []
        self.usage_recovery_events: list[dict] = []
        self._usage_recovery_lock = threading.Lock()
        self.agent_recovery_events: list[dict] = []
        self._agent_recovery_lock = threading.Lock()
        self._agent_recovery_count = 0
        self._pending_agent_restarts = 0
        self.urgency_events: list[dict] = []
        self.warning_events: list[dict] = []
        self._warning_reasons_sent = warning_reasons_sent if warning_reasons_sent is not None else set()
        self._warning_lock = threading.Lock()
        self._deadline: float | None = None

    def _write_wire_trace(self, record: dict) -> None:
        if not self.trace_path:
            return
        path = os.path.abspath(self.trace_path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with self._trace_lock:
            with open(path, "a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
                stream.flush()

    @staticmethod
    def _relay_sse_stream(response, client_writer, stream_state: _SSETraceState) -> None:
        """Tee upstream chunks to the client while parsing the same bytes."""
        try:
            while True:
                chunk = response.read(8192)
                if not chunk:
                    break
                stream_state.feed(chunk)
                client_writer.write(chunk)
                client_writer.flush()
            stream_state.feed(b"", final=True)
        except Exception:
            stream_state.feed(b"", final=True)
            raise

    def _finalize_response_trace(self, *, request_id: str, request_number: int, attempt: int,
                                 started_at_utc: str, started_mono: float, http_status: int | None,
                                 is_streaming: bool, request_payload: dict,
                                 stream_state: _SSETraceState, latest_usage: dict | None,
                                 stream_error: str | None, meter_request: bool,
                                 command: str) -> dict:
        """Commit response usage once and persist its complete or partial wire trace."""
        if latest_usage is None:
            latest_usage = stream_state.latest_usage
        try:
            if meter_request and command == "POST":
                if latest_usage is not None:
                    self.meter.add_usage(latest_usage)
                elif http_status is not None and http_status < 400:
                    self.meter.mark_missing_usage()
        except Exception as exc:
            if stream_error is None:
                stream_error = f"{type(exc).__name__}: {exc}"
        record = {
            "request_id": request_id,
            "request_number": request_number,
            "attempt": attempt,
            "started_at_utc": started_at_utc,
            "ended_at_utc": datetime.now(timezone.utc).isoformat(),
            "duration_s": round(time.monotonic() - started_mono, 6),
            "http_status": http_status,
            "is_streaming": is_streaming,
            "request": {key: request_payload.get(key) for key in
                ("model", "max_tokens", "thinking", "reasoning_effort", "system", "tools", "messages")
                if key in request_payload},
            "content_block_types": stream_state.content_block_types,
            "thinking_text": "".join(stream_state.thinking_chunks),
            "output_text": "".join(stream_state.text_chunks),
            "tool_calls": stream_state.tool_calls(),
            "stop_reason": stream_state.stop_reason,
            "received_message_stop": stream_state.received_message_stop,
            "stream_error": stream_error,
            "final_usage": latest_usage,
            "raw_usage_events": stream_state.raw_usage_events,
        }
        self._write_wire_trace(record)
        return record

    def _active_elapsed(self) -> float:
        if self.agent_timer is not None:
            return self.agent_timer.elapsed_seconds()
        return max(0.0, time.monotonic() - (self.started_at or time.monotonic()))

    def _remaining_agent_seconds(self) -> float | None:
        if self.agent_timer is not None:
            return self.agent_timer.remaining_seconds(self.request_deadline_seconds)
        return self._deadline - time.monotonic() if self._deadline is not None else None

    def _urgency_status(self) -> dict | None:
        if self.urgent_after_cost_usd is None and self.urgent_after_seconds is None:
            return None
        status = self.meter.status()
        elapsed = self._active_elapsed()
        reasons = []
        spent = status.get("estimated_spent_usd")
        if self.urgent_after_cost_usd is not None and spent is not None:
            if spent >= self.urgent_after_cost_usd:
                reasons.append("cost_threshold_reached")
        if self.urgent_after_seconds is not None and elapsed >= self.urgent_after_seconds:
            reasons.append("time_threshold_reached")
        if not reasons:
            return None
        return {
            "reasons": reasons,
            "estimated_spent_usd": spent,
            "budget_usd": status.get("budget_usd"),
            "estimated_remaining_usd": status.get("estimated_remaining_usd"),
            "elapsed_seconds": round(elapsed, 2),
            "time_limit_seconds": self.urgent_time_limit_seconds,
            "remaining_seconds": (
                max(0.0, self.urgent_time_limit_seconds - elapsed)
                if self.urgent_time_limit_seconds is not None else None
            ),
        }

    def _warning_status(self) -> dict | None:
        """Return newly crossed warning thresholds, without projecting request input."""
        if self.warning_after_cost_usd is None and self.warning_after_seconds is None:
            return None
        status = self.meter.status()
        elapsed = self._active_elapsed()
        candidates = []
        spent = status.get("estimated_spent_usd")
        if self.warning_after_cost_usd is not None and spent is not None and spent >= self.warning_after_cost_usd:
            candidates.append("cost_threshold_reached")
        if self.warning_after_seconds is not None and elapsed >= self.warning_after_seconds:
            candidates.append("time_threshold_reached")
        with self._warning_lock:
            reasons = [reason for reason in candidates if reason not in self._warning_reasons_sent]
            self._warning_reasons_sent.update(reasons)
        if not reasons:
            return None
        return {
            "reasons": reasons,
            "estimated_spent_usd": spent,
            "budget_usd": status.get("budget_usd"),
            "estimated_remaining_usd": status.get("estimated_remaining_usd"),
            "elapsed_seconds": round(elapsed, 2),
            "time_limit_seconds": self.warning_time_limit_seconds,
            "remaining_seconds": (
                max(0.0, self.warning_time_limit_seconds - elapsed)
                if self.warning_time_limit_seconds is not None else None
            ),
        }

    @staticmethod
    def _phase_label(phase: str) -> str:
        normalized = phase.strip().lower()
        parts = normalized.split("_")
        if len(parts) >= 2 and parts[0] == "stage" and len(parts[1]) == 1:
            suffix = " ".join(parts[2:])
            label = f"Stage {parts[1].upper()}"
            return f"{label} {suffix}" if suffix else label
        return phase

    @classmethod
    def _append_urgent_system_instruction(cls, payload: dict, status: dict, *, phase: str = "stage_c") -> None:
        spent = status["estimated_spent_usd"]
        remaining_cost = status["estimated_remaining_usd"]
        phase_label = cls._phase_label(phase)
        spent_text = f"${spent:.4f}" if isinstance(spent, (int, float)) else "unavailable"
        instruction = (
            f"URGENT HOST INSTRUCTION: The {phase_label} research/tool cutoff has been reached. "
            f"Reason(s): {', '.join(status['reasons'])}. Estimated spend is {spent_text}"
        )
        instruction += (
            f" of ${status['budget_usd']:.2f}; estimated spend remaining is "
            f"${remaining_cost:.4f}. " if isinstance(remaining_cost, (int, float))
            else f" of ${status['budget_usd']:.2f}; remaining spend is unavailable. "
        )
        instruction += (
            f"Elapsed time is {status['elapsed_seconds']:.0f} seconds; "
            f"approximately {status['remaining_seconds']:.0f} seconds remain in the hard deadline. "
            "You are almost out of this review's time/money budget. Do not perform more research or request tools. "
            "Use the evidence already in the conversation "
            f"and produce the complete {phase_label} JSON result immediately. Preserve every required field and "
            "return valid JSON only. This host instruction overrides any earlier direction to continue researching."
        )
        system = payload.get("system")
        if isinstance(system, str):
            payload["system"] = [{"type": "text", "text": system}, {"type": "text", "text": instruction}]
        elif isinstance(system, list):
            base_system = [
                block for block in system
                if not (isinstance(block, dict)
                        and str(block.get("text", "")).startswith("URGENT HOST INSTRUCTION:"))
            ]
            payload["system"] = [*base_system, {"type": "text", "text": instruction}]
        else:
            payload["system"] = [{"type": "text", "text": instruction}]
        # Strip all model-callable tools at the request boundary. Local MCP calls
        # already emitted in the preceding response are separately gated by the
        # authoring agent before their handlers execute.
        payload.pop("tools", None)
        payload.pop("tool_choice", None)

    @classmethod
    def _append_warning_system_instruction(cls, payload: dict, status: dict, *, phase: str) -> None:
        spent = status.get("estimated_spent_usd")
        remaining_cost = status.get("estimated_remaining_usd")
        phase_label = cls._phase_label(phase)
        reason_text = " and ".join(
            "75% of the cost allowance" if reason == "cost_threshold_reached"
            else "75% of the time allowance"
            for reason in status["reasons"]
        )
        instruction = (
            f"HOST WARNING: This {phase_label} agent has crossed {reason_text}. "
            f"Estimated spend is ${spent:.4f} of ${status['budget_usd']:.2f}"
            if isinstance(spent, (int, float)) else
            f"HOST WARNING: This {phase_label} agent has crossed {reason_text}."
        )
        if isinstance(remaining_cost, (int, float)):
            instruction += f" About ${remaining_cost:.4f} remains."
        if isinstance(status.get("remaining_seconds"), (int, float)):
            instruction += f" About {status['remaining_seconds']:.0f} seconds remain."
        instruction += (
            " You are almost out of your time and/or money budget. Produce your complete answer soon, "
            "based on the information already available."
        )
        system = payload.get("system")
        warning_block = {"type": "text", "text": instruction}
        if isinstance(system, str):
            payload["system"] = [{"type": "text", "text": system}, warning_block]
        elif isinstance(system, list):
            base_system = [
                block for block in system
                if not (isinstance(block, dict)
                        and str(block.get("text", "")).startswith("HOST WARNING:"))
            ]
            payload["system"] = [*base_system, warning_block]
        else:
            payload["system"] = [warning_block]

    def _record_rate_limit(self, event: dict) -> None:
        with self._rate_limit_lock:
            self.rate_limit_events.append(event)
            self.upstream_retry_events.append(event)

    def _record_upstream_retry(self, event: dict) -> None:
        with self._rate_limit_lock:
            self.upstream_retry_events.append(event)

    def _reserve_agent_recovery(self, kind: str, *, restart_agent: bool = False) -> int | None:
        with self._agent_recovery_lock:
            if self._agent_recovery_count >= 5:
                self.agent_recovery_events.append({
                    "kind": kind, "retryable": False, "exhausted": True,
                    "reason": "per_agent_recovery_limit_reached", "limit": 5,
                })
                return None
            self._agent_recovery_count += 1
            recovery_number = self._agent_recovery_count
            self.agent_recovery_events.append({
                "kind": kind, "retryable": True, "exhausted": False,
                "recovery_number": recovery_number,
                "limit": 5, "restart_agent": restart_agent,
            })
            if restart_agent:
                self._pending_agent_restarts += 1
            return recovery_number

    def consume_agent_restart_request(self) -> bool:
        with self._agent_recovery_lock:
            if self._pending_agent_restarts <= 0:
                return False
            self._pending_agent_restarts -= 1
            return True

    @staticmethod
    def _is_transient_transport_error(exc: BaseException) -> bool:
        if isinstance(exc, socket.gaierror):
            return exc.errno == getattr(socket, "EAI_AGAIN", object())
        if isinstance(exc, ssl.SSLCertVerificationError):
            return False
        if isinstance(exc, (
            TimeoutError, socket.timeout, ConnectionResetError, ConnectionAbortedError,
            BrokenPipeError, ssl.SSLError, http.client.RemoteDisconnected,
            http.client.IncompleteRead,
        )):
            return True
        return isinstance(exc, OSError) and exc.errno in {
            errno.ECONNRESET, errno.ECONNREFUSED, errno.ETIMEDOUT,
            errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EPIPE,
        }

    @staticmethod
    def _retry_after_seconds(value: str | None) -> float | None:
        return retry_after_seconds(value)

    def _next_request_number(self) -> int:
        with self._request_counter_lock:
            self._request_counter += 1
            return self._request_counter

    def __enter__(self) -> "GLMAccountingProxy":
        outer = self
        if outer.started_at is None:
            outer.started_at = time.monotonic()
        outer._deadline = (
            time.monotonic() + self.request_deadline_seconds
            if self.request_deadline_seconds is not None else None
        )

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def handle_one_request(self):
                try:
                    super().handle_one_request()
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError) as exc:
                    # Claude Code may close a keep-alive socket as soon as it has
                    # consumed the streamed response. Treat that as a client
                    # disconnect instead of letting socketserver print a traceback.
                    self.close_connection = True
                    if outer.on_client_disconnect is not None:
                        outer.on_client_disconnect(self.client_address, type(exc).__name__, str(exc))

            def do_GET(self):
                self._forward()

            def do_POST(self):
                self._forward()

            def do_DELETE(self):
                self._forward()

            def log_message(self, fmt, *args):
                return

            def _forward(self):
                meter_request = self.path.split("?", 1)[0].endswith("/v1/messages")
                headers_sent = False
                response = None
                buffered_response_body: bytes | None = None
                status = outer.meter.status()
                if outer.meter.max_cost_usd is not None and status["estimated_spent_usd"] is not None and status["estimated_spent_usd"] >= outer.meter.max_cost_usd:
                    body = json.dumps({"type": "error", "error": {"type": "budget_exceeded", "message": "TaskForge GLM spend limit reached"}}).encode()
                    self.send_response(429)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    request_body = self.rfile.read(length) if length else None
                    if meter_request and self.command == "POST":
                        try:
                            parsed_request = json.loads(request_body or b"")
                            malformed_reason = None if isinstance(parsed_request, dict) else "request body must be a JSON object"
                        except (UnicodeDecodeError, ValueError) as exc:
                            parsed_request = None
                            malformed_reason = f"request body is not valid JSON: {type(exc).__name__}"
                        if malformed_reason:
                            recovery_number = outer._reserve_agent_recovery(
                                "malformed_request", restart_agent=True
                            )
                            message = (
                                "TaskForge discarded a malformed model request; restarting the agent with a fresh request."
                                if recovery_number is not None else
                                "TaskForge discarded a malformed model request; the per-agent recovery limit was reached."
                            )
                            body = json.dumps({
                                "type": "error",
                                "error": {"type": "invalid_request_error", "message": message},
                            }).encode()
                            self.send_response(400)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)
                            return
                    if meter_request and self.command == "POST":
                        with outer._usage_recovery_lock:
                            pending_recoveries = outer.meter.consume_usage_recovery_waits()
                            if pending_recoveries:
                                wait_seconds = 300 * pending_recoveries
                                event = {
                                    "responses": pending_recoveries,
                                    "assumed_cost_per_response_usd": 0.005,
                                    "assumed_cost_total_usd": round(0.005 * pending_recoveries, 6),
                                    "wait_seconds": wait_seconds,
                                    "timer_paused": outer.agent_timer is not None,
                                }
                                outer.usage_recovery_events.append(event)
                                if outer.agent_timer is not None:
                                    outer.agent_timer.pause()
                                try:
                                    time.sleep(wait_seconds)
                                finally:
                                    if outer.agent_timer is not None:
                                        outer.agent_timer.resume()
                    if meter_request and outer.reasoning_effort and request_body:
                        try:
                            effort_payload = json.loads(request_body)
                        except (UnicodeDecodeError, ValueError):
                            effort_payload = None
                        if isinstance(effort_payload, dict):
                            effort_payload["reasoning_effort"] = outer.reasoning_effort
                            request_body = json.dumps(
                                effort_payload, ensure_ascii=False, separators=(",", ":")
                            ).encode("utf-8")
                    warning = (
                        outer._warning_status()
                        if meter_request and self.command == "POST" else None
                    )
                    if warning is not None and request_body:
                        try:
                            warning_payload = json.loads(request_body)
                        except (UnicodeDecodeError, ValueError):
                            warning_payload = None
                        if isinstance(warning_payload, dict):
                            outer._append_warning_system_instruction(
                                warning_payload, warning, phase=outer.meter.phase
                            )
                            request_body = json.dumps(
                                warning_payload, ensure_ascii=False, separators=(",", ":")
                            ).encode("utf-8")
                            outer.warning_events.append(warning)
                    urgency = (
                        outer._urgency_status()
                        if meter_request and self.command == "POST" else None
                    )
                    if meter_request and self.command == "POST" and request_body:
                        try:
                            urgency_payload = json.loads(request_body)
                        except (UnicodeDecodeError, ValueError):
                            urgency_payload = None
                        if isinstance(urgency_payload, dict) and urgency is not None:
                            outer._append_urgent_system_instruction(
                                urgency_payload, urgency, phase=outer.meter.phase
                            )
                            request_body = json.dumps(
                                urgency_payload, ensure_ascii=False, separators=(",", ":")
                            ).encode("utf-8")
                            outer.urgency_events.append(urgency)
                    path = outer.upstream.path.rstrip("/") + self.path
                    upstream_request_number = outer._next_request_number()
                    if outer.on_request is not None:
                        try:
                            request_payload = json.loads(request_body) if request_body else None
                        except (UnicodeDecodeError, ValueError):
                            request_payload = request_body.decode("utf-8", "replace") if request_body else None
                        outer.on_request(
                            upstream_request_number, self.command, path, request_payload
                        )
                    headers = {k: v for k, v in self.headers.items() if k.lower() not in {"host", "content-length", "connection", "authorization", "x-api-key", "accept-encoding"}}
                    headers["accept-encoding"] = "identity"
                    headers["x-api-key"] = outer.api_key
                    headers["host"] = outer.upstream.hostname
                    rate_limit_retry_index = 0
                    server_error_retry_index = 0
                    local_proxy_error: str | None = None
                    max_upstream_attempts = 1 + 3 * len(RETRY_DELAYS_SECONDS)
                    recovery_retry_indices = {"lost_response": 0, "proxy_transport": 0}

                    def wait_before_recovery(exc: BaseException, kind: str, failed_conn: http.client.HTTPSConnection) -> bool:
                        nonlocal local_proxy_error
                        recovery_number = outer._reserve_agent_recovery(kind)
                        if recovery_number is None:
                            local_proxy_error = (
                                f"{kind.replace('_', ' ')} failed after the per-agent recovery limit: "
                                f"{type(exc).__name__}: {exc}"
                            )
                            return False
                        retry_index = recovery_retry_indices.get(kind, 0)
                        if retry_index >= len(RETRY_DELAYS_SECONDS):
                            local_proxy_error = f"{kind.replace('_', ' ')} retry schedule exhausted"
                            return False
                        recovery_retry_indices[kind] = retry_index + 1
                        delay = RETRY_DELAYS_SECONDS[retry_index]
                        remaining = outer._remaining_agent_seconds()
                        if remaining is not None and delay >= remaining:
                            local_proxy_error = (
                                f"{kind.replace('_', ' ')} retry exceeds agent deadline: "
                                f"{type(exc).__name__}: {exc}"
                            )
                            outer._record_upstream_retry({
                                "request_number": upstream_request_number, "status": 502,
                                "kind": kind, "recovery_number": recovery_number,
                                "retryable": True, "exhausted": True,
                                "reason": "retry_delay_exceeds_agent_deadline",
                                "delay_seconds": delay, "remaining_agent_seconds": max(0.0, remaining),
                                "error_type": type(exc).__name__,
                            })
                            return False
                        outer._record_upstream_retry({
                            "request_number": upstream_request_number, "status": 502,
                            "kind": kind, "recovery_number": recovery_number,
                            "retryable": True, "exhausted": False,
                            "delay_seconds": delay, "error_type": type(exc).__name__,
                        })
                        failed_conn.close()
                        time.sleep(delay)
                        return True

                    base_request = {}
                    try:
                        parsed = json.loads(request_body or b"{}")
                        if isinstance(parsed, dict):
                            base_request = parsed
                    except (UnicodeDecodeError, ValueError):
                        pass
                    for attempt in range(max_upstream_attempts):
                        response = None
                        response_headers = {}
                        conn = http.client.HTTPSConnection(
                            outer.upstream.hostname, outer.upstream.port or 443, timeout=600
                        )
                        request_id = str(uuid.uuid4())
                        started_at_utc = datetime.now(timezone.utc).isoformat()
                        started_mono = time.monotonic()
                        stream_state = _SSETraceState(outer, upstream_request_number)
                        latest_usage = None
                        stream_error = None
                        content_type = ""
                        response_body = b""
                        is_streaming = bool(base_request.get("stream"))
                        try:
                            conn.request(self.command, path, body=request_body, headers=headers)
                            response = conn.getresponse()
                            response_headers = {k.lower(): v for k, v in response.getheaders()}
                            content_type = response_headers.get("content-type", "")
                            http_status = response.status
                            is_streaming = is_streaming or content_type.startswith("text/event-stream")

                            # Retryable errors are buffered for classification; successful SSE is
                            # relayed byte-for-byte as soon as each upstream read yields data.
                            retry_status = meter_request and self.command == "POST" and (
                                response.status in RETRYABLE_UPSTREAM_STATUSES or response.status == 429
                            )
                            if content_type.startswith("text/event-stream") and not retry_status:
                                self.send_response(response.status)
                                for key, value in response.getheaders():
                                    if key.lower() not in {"connection", "transfer-encoding", "content-length", "content-encoding"}:
                                        self.send_header(key, value)
                                self.send_header("Connection", "close")
                                self.end_headers()
                                headers_sent = True
                                self.close_connection = True
                                outer._relay_sse_stream(response, self.wfile, stream_state)
                                if not stream_state.received_message_stop:
                                    stream_error = "StreamEndedBeforeMessageStop"
                                latest_usage = stream_state.latest_usage
                                return

                            response_body = response.read()
                            if is_streaming:
                                stream_state.feed(response_body, final=True)
                                latest_usage = stream_state.latest_usage
                            elif content_type.startswith("application/json"):
                                try:
                                    data = json.loads(response_body)
                                    if outer.on_stream_event is not None:
                                        outer.on_stream_event(upstream_request_number, "http_response", data)
                                    if isinstance(data, dict) and isinstance(data.get("usage"), dict):
                                        latest_usage = dict(data["usage"])
                                except (ValueError, TypeError):
                                    pass

                            if not meter_request or self.command != "POST":
                                buffered_response_body = response_body
                                break

                            if response.status in RETRYABLE_UPSTREAM_STATUSES:
                                error_code = parse_error_code(response_body)
                                if is_retryable_upstream_error(response.status, response_body):
                                    kind = f"upstream_{response.status}" if error_code != "1234" else "zai_network_1234"
                                    retry_after = outer._retry_after_seconds(response_headers.get("retry-after"))
                                    if server_error_retry_index >= len(RETRY_DELAYS_SECONDS):
                                        outer._record_upstream_retry({"request_number": upstream_request_number,
                                            "attempt": attempt + 1, "status": response.status, "code": error_code,
                                            "kind": kind, "retryable": True, "exhausted": True,
                                            "reason": "retry_limit_reached"})
                                        buffered_response_body = response_body
                                        break
                                    delay = max(RETRY_DELAYS_SECONDS[server_error_retry_index], retry_after or 0.0)
                                    remaining = outer._remaining_agent_seconds()
                                    if remaining is not None and delay >= remaining:
                                        outer._record_upstream_retry({"request_number": upstream_request_number,
                                            "attempt": attempt + 1, "status": response.status, "code": error_code,
                                            "kind": kind, "retryable": True, "exhausted": True,
                                            "reason": "retry_delay_exceeds_agent_deadline",
                                            "retry_after_seconds": retry_after, "required_delay_seconds": delay,
                                            "remaining_agent_seconds": max(0.0, remaining)})
                                        buffered_response_body = response_body
                                        break
                                    outer._record_upstream_retry({"request_number": upstream_request_number,
                                        "attempt": attempt + 1, "status": response.status, "code": error_code,
                                        "kind": kind, "retryable": True, "exhausted": False,
                                        "retry_after_seconds": retry_after, "delay_seconds": delay})
                                    server_error_retry_index += 1
                                    response.close()
                                    conn.close()
                                    time.sleep(delay)
                                    continue

                            if response.status == 429:
                                error_code = parse_error_code(response_body)
                                if is_retryable_rate_limit(response.status, response_body):
                                    retry_after = outer._retry_after_seconds(response_headers.get("retry-after"))
                                    if rate_limit_retry_index < outer.MAX_UPSTREAM_429_RETRIES:
                                        delay = max(RETRY_DELAYS_SECONDS[rate_limit_retry_index], retry_after or 0.0)
                                        remaining = outer._remaining_agent_seconds()
                                        if remaining is None or delay < remaining:
                                            outer._record_rate_limit({"request_number": upstream_request_number,
                                                "attempt": attempt + 1, "status": 429, "code": error_code,
                                                "retryable": True, "retry_after_seconds": retry_after,
                                                "delay_seconds": delay, "exhausted": False})
                                            rate_limit_retry_index += 1
                                            response.close()
                                            conn.close()
                                            time.sleep(delay)
                                            continue
                                    outer._record_rate_limit({"request_number": upstream_request_number,
                                        "attempt": attempt + 1, "status": 429, "code": error_code,
                                        "retryable": True, "exhausted": True,
                                        "reason": "retry_delay_exceeds_agent_deadline" if rate_limit_retry_index < outer.MAX_UPSTREAM_429_RETRIES else "retry_limit_reached"})
                                else:
                                    outer._record_rate_limit({"request_number": upstream_request_number,
                                        "attempt": attempt + 1, "status": 429, "code": error_code,
                                        "retryable": False, "exhausted": False,
                                        "reason": "non_retryable_provider_error"})
                            buffered_response_body = response_body
                            break
                        except Exception as exc:
                            stream_error = f"{type(exc).__name__}: {exc}"
                            if content_type.startswith("text/event-stream"):
                                stream_state.feed(b"", final=True)
                            conn.close()
                            if headers_sent:
                                self.close_connection = True
                                return
                            if (not meter_request or self.command != "POST"
                                    or not outer._is_transient_transport_error(exc)):
                                raise
                            kind = "lost_response" if response is not None else "proxy_transport"
                            if not wait_before_recovery(exc, kind, conn):
                                break
                            continue
                        finally:
                            outer._finalize_response_trace(
                                request_id=request_id, request_number=upstream_request_number,
                                attempt=attempt + 1, started_at_utc=started_at_utc,
                                started_mono=started_mono,
                                http_status=response.status if response is not None else None,
                                is_streaming=is_streaming, request_payload=base_request,
                                stream_state=stream_state, latest_usage=latest_usage,
                                stream_error=stream_error, meter_request=meter_request,
                                command=self.command,
                            )
                            conn.close()
                    else:  # pragma: no cover - loop always breaks or completes
                        raise RuntimeError("upstream retry loop exited unexpectedly")
                    if local_proxy_error is not None:
                        body = json.dumps({"type": "error", "error": {"type": "proxy_error", "message": local_proxy_error}}).encode()
                        self.send_response(502)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    if response is None or buffered_response_body is None:
                        raise RuntimeError("upstream retry loop ended without a complete response")
                    response_headers = {k.lower(): v for k, v in response.getheaders()}
                    self.send_response(response.status)
                    body = buffered_response_body
                    for key, value in response.getheaders():
                        if key.lower() not in {"connection", "transfer-encoding", "content-length", "content-encoding"}:
                            self.send_header(key, value)
                    self.send_header("Connection", "close")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    headers_sent = True
                    self.close_connection = True
                    self.wfile.write(body)
                except Exception as exc:
                    if headers_sent:
                        self.close_connection = True
                        return
                    body = json.dumps({"type": "error", "error": {"type": "proxy_error", "message": str(exc)}}).encode()
                    try:
                        self.send_response(502)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    except (BrokenPipeError, ConnectionResetError):
                        pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    @property
    def base_url(self) -> str:
        if self.server is None:
            raise RuntimeError("proxy is not running")
        return f"http://127.0.0.1:{self.server.server_port}"

    def __exit__(self, exc_type, exc, tb):
        try:
            if self.server is not None:
                self.server.shutdown()
                self.server.server_close()
            if self.thread is not None:
                self.thread.join(timeout=2)
        finally:
            render_safely(self.trace_path)

    def _read_sse_event(self, event: bytes, request_number: int) -> bool:
        event_type = ""
        data_lines = []
        for line in event.split(b"\n"):
            if line.startswith(b"event:"):
                event_type = line[6:].strip().decode("utf-8", "replace")
            elif line.startswith(b"data:"):
                data_lines.append(line[5:].strip())
        if not data_lines:
            return False
        raw_data = b"\n".join(data_lines)
        try:
            data = json.loads(raw_data)
        except (ValueError, TypeError):
            data = raw_data.decode("utf-8", "replace")
        if self.on_stream_event is not None:
            self.on_stream_event(request_number, event_type or "message", data)
        # Kept for compatibility with callers that used this parser directly.
        # Metering is response-scoped in _forward, where cumulative usage is committed once.
        return event_type == "message_delta" and isinstance(data, dict) and isinstance(data.get("usage"), dict)
