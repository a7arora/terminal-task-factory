import json
import socket
import time
from datetime import datetime, timezone
from io import BytesIO

from infra.glm_accounting_proxy import GLMAccountingProxy, GLMUsageMeter, _SSETraceState


def _event(kind, data):
    return f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


def test_sse_parser_keeps_partial_json_across_arbitrary_chunks():
    proxy = GLMAccountingProxy("https://api.example.test", "key", GLMUsageMeter())
    parser = _SSETraceState(proxy, 1)
    raw = _event("content_block_delta", {
        "type": "content_block_delta", "index": 0,
        "delta": {"type": "thinking_delta", "thinking": "Reasoning π across chunks"},
    })
    split = raw.index(b"\xcf") + 1

    parser.feed(raw[:split])
    assert parser.thinking_chunks == []
    parser.feed(raw[split:], final=True)

    assert "".join(parser.thinking_chunks) == "Reasoning π across chunks"


def _proxy_and_state(tmp_path):
    trace_path = tmp_path / "model-wire-trace.jsonl"
    meter = GLMUsageMeter()
    proxy = GLMAccountingProxy(
        "https://api.example.test", "test-key", meter, trace_path=trace_path,
    )
    return proxy, _SSETraceState(proxy, 1), trace_path


def _finalize(proxy, parser, *, http_status=200, stream_error=None):
    return proxy._finalize_response_trace(
        request_id="test-id", request_number=1, attempt=1,
        started_at_utc=datetime.now(timezone.utc).isoformat(), started_mono=time.monotonic(),
        http_status=http_status, is_streaming=True,
        request_payload={"model": "glm-test", "max_tokens": 64, "thinking": {"type": "enabled"},
                         "system": "sys", "tools": [{"name": "sample"}],
                         "messages": [{"role": "user", "content": "hi"}]},
        stream_state=parser, latest_usage=parser.latest_usage,
        stream_error=stream_error, meter_request=True, command="POST",
    )


def test_cumulative_usage_is_committed_once_and_raw_events_are_kept(tmp_path):
    events = [
        _event("message_delta", {"type": "message_delta", "delta": {"stop_reason": None},
                                 "usage": {"input_tokens": 10, "output_tokens": 4}}),
        _event("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                                 "usage": {"input_tokens": 10, "output_tokens": 9}}),
        _event("message_stop", {"type": "message_stop"}),
    ]
    proxy, parser, _ = _proxy_and_state(tmp_path)
    for event in events:
        parser.feed(event)
    trace = _finalize(proxy, parser)

    assert proxy.meter.input_tokens == 10
    assert proxy.meter.output_tokens == 9
    assert proxy.meter.responses_with_usage == 1
    assert trace["final_usage"] == {"input_tokens": 10, "output_tokens": 9}
    assert len(trace["raw_usage_events"]) == 2
    assert trace["stop_reason"] == "end_turn"
    assert trace["received_message_stop"] is True


def test_thinking_only_max_tokens_response_is_traced(tmp_path):
    events = [
        _event("content_block_start", {"type": "content_block_start", "index": 0,
                                        "content_block": {"type": "thinking"}}),
        _event("content_block_delta", {"type": "content_block_delta", "index": 0,
                                        "delta": {"type": "thinking_delta", "thinking": "private analysis"}}),
        _event("message_delta", {"type": "message_delta", "delta": {"stop_reason": "max_tokens"},
                                 "usage": {"input_tokens": 8, "output_tokens": 64}}),
        _event("message_stop", {"type": "message_stop"}),
    ]
    proxy, parser, _ = _proxy_and_state(tmp_path)
    for event in events:
        parser.feed(event)
    trace = _finalize(proxy, parser)

    assert trace["content_block_types"] == ["thinking"]
    assert trace["thinking_text"] == "private analysis"
    assert trace["output_text"] == ""
    assert trace["tool_calls"] == []
    assert trace["stop_reason"] == "max_tokens"
    assert trace["received_message_stop"] is True
    assert trace["request"]["messages"] == [{"role": "user", "content": "hi"}]


def test_partial_thinking_is_flushed_when_upstream_disconnects(tmp_path):
    partial = _event("content_block_start", {"type": "content_block_start", "index": 0,
                                              "content_block": {"type": "thinking"}})
    partial += _event("content_block_delta", {"type": "content_block_delta", "index": 0,
                                               "delta": {"type": "thinking_delta", "thinking": "unfinished"}})
    proxy, parser, trace_path = _proxy_and_state(tmp_path)
    class DisconnectingResponse:
        def __init__(self):
            self.chunks = iter([partial, None])

        def read(self, _amount):
            chunk = next(self.chunks)
            if chunk is None:
                raise socket.timeout("upstream stream timed out")
            return chunk

    forwarded = BytesIO()
    try:
        proxy._relay_sse_stream(DisconnectingResponse(), forwarded, parser)
    except socket.timeout as exc:
        _finalize(proxy, parser, stream_error=f"{type(exc).__name__}: {exc}")

    trace = json.loads(trace_path.read_text(encoding="utf-8").strip())
    assert forwarded.getvalue() == partial
    assert trace["thinking_text"] == "unfinished"
    assert trace["received_message_stop"] is False
    assert trace["stream_error"].startswith("TimeoutError:") or trace["stream_error"].startswith("socket.timeout:")
