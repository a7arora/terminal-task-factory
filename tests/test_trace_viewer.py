import json
from unittest.mock import patch

from infra.trace_viewer import anomalies, render_safely, render_trace, side_call, tool_results


def record(messages=None, **kwargs):
    return {"request": {"model": "test", "system": "unique system prompt",
                        "tools": [{"name": "example"}],
                        "messages": messages or [{"role": "user", "content": "unique user prompt"}]},
            "http_status": 200, "final_usage": {"input_tokens": 10, "output_tokens": 2,
                                               "cache_read_input_tokens": 0}, **kwargs}


def write_trace(tmp_path, records):
    path = tmp_path / "model-wire-trace.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def test_prefix_dedup_and_tool_pairing(tmp_path):
    first = record(tool_calls=[{"id": "a", "name": "example", "input_json": '{"x":1}'}])
    messages = first["request"]["messages"] + [
        {"role": "assistant", "content": [{"type": "tool_use", "id": "a"}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": "answer"}]}]
    second = record(messages)
    assert tool_results(first, second)["a"] == "answer"
    path = write_trace(tmp_path, [first, second])
    page = render_trace(path).read_text(encoding="utf-8")
    assert page.count("unique system prompt") == 1
    assert page.count("unique user prompt") == 1
    assert "answer" in page and "Tool · example" in page
    assert json.loads(path.read_text().splitlines()[0]) == first


def test_openai_results_and_missing():
    first = record()
    second = record(first["request"]["messages"] + [
        {"role": "tool", "tool_call_id": "b", "content": "result"}])
    assert tool_results(first, second) == {"b": "result"}


def test_sdk_side_call_and_anomalies(tmp_path):
    side = record()
    side["request"].update(tools=[], system="Generate a short title for this coding session")
    assert side_call(side)
    bad = record(stop_reason="max_tokens", http_status=503, duration_s=61, stream_error="oops")
    assert set(anomalies(bad, 2)) == {"max_tokens", "HTTP 503", "slow response", "stream error", "no cache read"}
    page = render_trace(write_trace(tmp_path, [record(), side, bad])).read_text()
    assert 'class="sidecall"' in page and 'class="flagged"' in page


def test_trailing_corruption_and_html_escaping(tmp_path):
    path = write_trace(tmp_path, [record(output_text="<script>alert(1)</script>")])
    with path.open("a") as stream:
        stream.write('{"broken":')
    page = render_trace(path).read_text()
    assert "Corrupted JSONL line 2" in page
    assert "&lt;script&gt;" in page
    assert "<script>alert(1)</script>" not in page


def test_viewer_failure_is_nonfatal(tmp_path, caplog):
    path = write_trace(tmp_path, [record()])
    with patch("infra.trace_viewer.render_trace", side_effect=ValueError("failure")):
        render_safely(path)
    assert "Could not render trace viewer" in caplog.text
