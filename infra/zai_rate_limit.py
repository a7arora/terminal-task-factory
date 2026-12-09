"""Shared retry policy for transient Z.ai rate limiting across all call paths."""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, TypeVar

T = TypeVar("T")

RETRY_DELAYS_SECONDS = (10, 30, 60, 300, 600)
RETRYABLE_ZAI_ERROR_CODES = frozenset({"1302", "1305"})
RETRYABLE_502_DELAYS_SECONDS = (10, 30, 60, 300, 600)
RETRYABLE_UPSTREAM_STATUSES = frozenset({500, 502, 503, 504})


def parse_error_code(body: bytes | str | dict[str, Any] | None) -> str | None:
    if isinstance(body, bytes):
        body = body.decode("utf-8", errors="replace")
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except (ValueError, TypeError):
            return None
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    code = error.get("code") if isinstance(error, dict) else body.get("code")
    return str(code) if code is not None else None


def parse_error_type(body: bytes | str | dict[str, Any] | None) -> str | None:
    if isinstance(body, bytes):
        body = body.decode("utf-8", errors="replace")
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except (ValueError, TypeError):
            return None
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    error_type = error.get("type") if isinstance(error, dict) else None
    return str(error_type) if error_type is not None else None


def is_retryable_rate_limit(status: int | None, body: bytes | str | dict[str, Any] | None) -> bool:
    return status == 429 and parse_error_code(body) in RETRYABLE_ZAI_ERROR_CODES


def is_retryable_upstream_502(status: int | None, body: bytes | str | dict[str, Any] | None) -> bool:
    """Retry transient upstream 502s, but never TaskForge's usage safety stop."""
    return status == 502 and parse_error_type(body) != "usage_unavailable"


def is_retryable_upstream_error(status: int | None, body: bytes | str | dict[str, Any] | None) -> bool:
    """Retry selected upstream server failures and Z.AI's documented network code."""
    if parse_error_type(body) == "usage_unavailable":
        return False
    return status in RETRYABLE_UPSTREAM_STATUSES or parse_error_code(body) == "1234"


def retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


def response_details(exc: BaseException) -> tuple[int | None, bytes | str | dict[str, Any] | None, Any]:
    """Extract HTTP status, provider body, and headers from urllib/httpx SDK errors."""
    response = getattr(exc, "response", None)
    status = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if response is not None:
        status = getattr(response, "status_code", status)
    body: Any = getattr(exc, "body", None)
    headers = getattr(exc, "headers", None)
    if response is not None:
        headers = getattr(response, "headers", headers)
        if body is None:
            try:
                body = response.json()
            except Exception:
                body = getattr(response, "text", None)
    if body is None and hasattr(exc, "read"):
        try:
            body = exc.read()
            setattr(exc, "_taskforge_body", body)
        except Exception:
            pass
    if body is None:
        body = getattr(exc, "detail", None)
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError):
        status = None
    return status, body, headers


def call_with_retry(
    request: Callable[[], T],
    *,
    events: list[dict[str, Any]] | None = None,
    stage: str,
    deadline: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Retry transient Z.ai HTTP 429s and selected upstream server failures.

    ``deadline`` is a monotonic timestamp. A server Retry-After value can extend
    a configured delay, but never shortens the shared schedule.
    """
    event_log = events if events is not None else []
    rate_limit_retry_index = 0
    server_error_retry_index = 0
    for _ in range(len(RETRY_DELAYS_SECONDS) * 2 + 1):
        try:
            return request()
        except Exception as exc:
            status, body, headers = response_details(exc)
            code = parse_error_code(body)
            retryable_rate_limit = is_retryable_rate_limit(status, body)
            retryable_server_error = is_retryable_upstream_error(status, body)
            if not retryable_rate_limit and not retryable_server_error:
                if status == 429:
                    event_log.append({"stage": stage, "status": status, "code": code,
                                      "retryable": False, "exhausted": False,
                                      "reason": "non_retryable_provider_error"})
                elif status == 502 and parse_error_type(body) == "usage_unavailable":
                    event_log.append({"stage": stage, "status": status, "kind": "usage_unavailable",
                                      "retryable": False, "exhausted": False,
                                      "reason": "fail_closed_unmetered_response"})
                raise
            if retryable_rate_limit:
                retry_index = rate_limit_retry_index
                delays = RETRY_DELAYS_SECONDS
                event_kind = "rate_limit"
            else:
                retry_index = server_error_retry_index
                delays = RETRY_DELAYS_SECONDS
                event_kind = f"upstream_{status}" if status is not None else "zai_network_1234"
            if retry_index >= len(delays):
                event_log.append({"stage": stage, "status": status, "code": code,
                                  "attempt": retry_index + 1, "kind": event_kind,
                                  "retryable": True, "exhausted": True,
                                  "reason": "retry_limit_reached"})
                raise
            header_value = None
            if headers is not None:
                try:
                    header_value = headers.get("retry-after") or headers.get("Retry-After")
                except AttributeError:
                    pass
            server_delay = retry_after_seconds(header_value)
            delay = max(delays[retry_index], server_delay or 0.0)
            remaining = deadline - time.monotonic() if deadline is not None else None
            if remaining is not None and delay >= remaining:
                event_log.append({"stage": stage, "status": status, "code": code,
                                  "attempt": retry_index + 1, "kind": event_kind,
                                  "retryable": True,
                                  "exhausted": True, "reason": "retry_delay_exceeds_deadline",
                                  "delay_seconds": delay, "remaining_seconds": max(0.0, remaining)})
                raise
            event_log.append({"stage": stage, "status": status, "code": code,
                              "attempt": retry_index + 1, "kind": event_kind,
                              "retryable": True,
                              "exhausted": False, "delay_seconds": delay,
                              "retry_after_seconds": server_delay})
            sleep(delay)
            if retryable_rate_limit:
                rate_limit_retry_index += 1
            else:
                server_error_retry_index += 1
    raise AssertionError("unreachable")
