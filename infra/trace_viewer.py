"""Offline HTML viewer for model wire traces. The JSONL remains authoritative."""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
from pathlib import Path
import webbrowser
from datetime import datetime

log = logging.getLogger(__name__)


def esc(value):
    return html.escape(str(value), quote=True)


def formatted(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return value
    return json.dumps(value, ensure_ascii=False, indent=2)


def pre(value):
    return "<pre>" + esc(formatted(value)) + "</pre>"


def blocks(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return content if isinstance(content, list) else []


def side_call(record):
    request = record.get("request") or {}
    system = formatted(request.get("system", "")).lower()
    return not request.get("tools") and ("session" in system or "conversation" in system) and (
        "naming" in system or "title" in system or "name the" in system
        or "name a" in system or "generate a short" in system
    )


def token_usage(record):
    usage = record.get("final_usage") or {}
    details = usage.get("prompt_tokens_details") or {}
    cached = usage.get("cache_read_input_tokens", usage.get("cache_read_tokens",
             usage.get("cached_tokens", usage.get("prompt_cache_hit_tokens", details.get("cached_tokens")))))
    return (usage.get("input_tokens", usage.get("prompt_tokens")), cached,
            usage.get("output_tokens", usage.get("completion_tokens")))


def anomalies(record, turn):
    flags = []
    if record.get("stop_reason") == "max_tokens":
        flags.append("max_tokens")
    if record.get("http_status") != 200:
        flags.append("HTTP " + str(record.get("http_status")))
    if record.get("stream_error") is not None:
        flags.append("stream error")
    if (record.get("duration_s") or 0) > 60:
        flags.append("slow response")
    if turn >= 2 and token_usage(record)[1] == 0:
        flags.append("no cache read")
    return flags


def tool_results(current, following):
    """Read only newly appended results, including Anthropic and OpenAI formats."""
    old = (current.get("request") or {}).get("messages") or []
    new = (following.get("request") or {}).get("messages") or []
    common = 0
    while common < min(len(old), len(new)) and old[common] == new[common]:
        common += 1
    results = {}
    for message in new[common:]:
        if not isinstance(message, dict):
            continue
        if message.get("role") == "tool":
            results[message.get("tool_call_id")] = message.get("content")
        for block in blocks(message.get("content")):
            if isinstance(block, dict) and block.get("type") == "tool_result":
                results[block.get("tool_use_id")] = block.get("content")
    return results


def read_trace(path):
    records, warnings = [], []
    with Path(path).open(encoding="utf-8", errors="replace") as stream:
        for number, line in enumerate(stream, 1):
            try:
                record = json.loads(line)
                if not isinstance(record, dict):
                    raise ValueError("expected an object")
                records.append(record)
            except ValueError as exc:
                warnings.append(f"Corrupted JSONL line {number}: {exc}")
    return records, warnings


def render_trace(path):
    path = Path(path)
    records, warnings = read_trace(path)
    main = [r for r in records if not side_call(r)]
    models = sorted({str((r.get("request") or {}).get("model")) for r in records
                     if (r.get("request") or {}).get("model")})
    usage = [token_usage(r) for r in records]
    totals = [sum(u[i] for u in usage if isinstance(u[i], (int, float))) for i in range(3)]
    elapsed = sum(r.get("duration_s") or 0 for r in records)
    try:
        starts = [datetime.fromisoformat(r["started_at_utc"]) for r in records]
        ends = [datetime.fromisoformat(r["ended_at_utc"]) for r in records]
        elapsed = (max(ends) - min(starts)).total_seconds()
    except (KeyError, TypeError, ValueError):
        pass
    parts = ['<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
             '<title>Model wire trace</title><style>' + CSS + '</style><body><main>',
             '<header><h1>Model wire trace</h1>',
             f'<div class="stats">{len(main)} turns · {elapsed:.2f}s wall time · {totals[0]:,} input · {totals[1]:,} cache read · {totals[2]:,} output tokens</div>',
             '<p>Models: ' + esc(", ".join(models) or "unknown") + '</p>',
             '<button id="thinking">Expand all thinking</button> <button id="side">Hide SDK side-calls</button>']
    turn = 0
    annotated = []
    for r in records:
        side = side_call(r)
        if not side:
            turn += 1
        flags = anomalies(r, turn if not side else 0)
        annotated.append((side, turn, flags))
        if flags:
            annotated_id = len(annotated) - 1
            parts.append(f' <a class="badge" href="#record-{annotated_id}">{esc(", ".join(flags))}</a>')
    parts.append('</header>')
    for warning in warnings:
        parts.append('<p class="warning">' + esc(warning) + '</p>')
    if main:
        request = main[0].get("request") or {}
        messages = request.get("messages") or []
        initial = next((m.get("content") for m in messages if isinstance(m, dict) and m.get("role") == "user"), "")
        system = request.get("system") or [m.get("content") for m in messages
                                           if isinstance(m, dict) and m.get("role") == "system"]
        for label, value in (("System prompt", system), ("Tool schemas", request.get("tools") or []),
                             ("Initial user prompt", initial)):
            size = len(value if isinstance(value, str) else formatted(value))
            parts.append(f'<details><summary>{label} · {size:,} characters</summary>{pre(value)}</details>')
    main_index = 0
    for index, r in enumerate(records):
        side, number, flags = annotated[index]
        if side:
            parts.append(f'<details class="sidecall" id="record-{index}"><summary>SDK side-call · {esc(r.get("duration_s"))}s</summary>{pre(r.get("output_text", ""))}{pre(r.get("request") or {})}</details>')
            continue
        following = main[main_index + 1] if main_index + 1 < len(main) else {}
        results = tool_results(r, following)
        main_index += 1
        inp, cached, out = token_usage(r)
        label = (f'Turn {number} · request {r.get("request_number", "—")} · attempt {r.get("attempt", "—")} · '
                 f'{r.get("duration_s", "—")}s · input {inp if inp is not None else "—"} '
                 f'(cache {cached if cached is not None else "—"}) · output {out if out is not None else "—"} · '
                 f'{r.get("stop_reason") or "—"} · HTTP {r.get("http_status")}')
        parts.append(f'<section id="record-{index}" class="{"flagged" if flags else "turn"}"><h2>{esc(label)}</h2>')
        if flags:
            parts.append('<span class="badge">' + esc(", ".join(flags)) + '</span>')
        thinking = r.get("thinking_text") or ""
        if thinking:
            parts.append(f'<details class="thinking"><summary>Thinking · {len(thinking.split()):,} words · {len(thinking):,} characters</summary><div class="bubble">{esc(thinking)}</div></details>')
        output = r.get("output_text") or ""
        if output:
            try:
                parsed = json.loads(output)
                body = pre(parsed)
            except (ValueError, TypeError):
                body = '<div class="bubble">' + esc(output) + '</div>'
            parts.append(body)
        for call in r.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            function = call.get("function") or {}
            name = call.get("name") or function.get("name") or "tool"
            args = call.get("input_json", call.get("input", function.get("arguments", "")))
            result = results.get(call.get("id"))
            parts.append('<article><h3>Tool · ' + esc(name) + '</h3>' + pre(args) +
                         '<h3>Result</h3>' + (pre(result) if result is not None else '<p>Result missing or truncated.</p>') + '</article>')
        if r.get("stream_error") is not None:
            parts.append('<p class="warning">' + esc(r["stream_error"]) + '</p>')
        parts.append('</section>')
    parts.append('</main><script>' + JS + '</script></body></html>')
    destination = path.with_suffix(".html")
    # Replace atomically so an interrupted render leaves any previous viewer intact.
    import tempfile
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
            temp = Path(f.name)
            f.write("".join(parts))
        os.replace(temp, destination)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    return destination


def render_safely(path):
    try:
        if not path or not Path(path).is_file():
            return
        render_trace(path)
    except Exception:
        log.warning("Could not render trace viewer for %s", path, exc_info=True)


CSS = """
*{box-sizing:border-box}body{margin:0;background:#101722;color:#e4eaf3;font:15px/1.55 system-ui,sans-serif}
main{max-width:1050px;margin:auto;padding:20px}header,section,article,details{border:1px solid #344254;border-radius:10px;padding:14px;margin:12px 0;background:#192333}
header{background:#202d40}h1,h2,h3{margin:0 0 8px}h2{font-size:15px;color:#a9c8f5}h3{font-size:14px}
summary,button{cursor:pointer}button,.badge{border:1px solid #50617a;border-radius:8px;padding:6px 10px;background:#27384d;color:inherit}
.badge,.warning,.flagged{border-color:#e49b42}.badge,.warning{color:#ffd291}.flagged{border-width:2px}
pre,.bubble{white-space:pre-wrap;overflow-wrap:anywhere;background:#111b29;border-radius:8px;padding:12px;margin:8px 0}
pre{font:13px/1.5 ui-monospace,monospace}.sidecall{opacity:.72}.stats{font-weight:600}a{text-decoration:none}
"""
JS = """
document.getElementById('thinking').onclick=function(){
 const items=[...document.querySelectorAll('details.thinking')], open=items.some(x=>!x.open);
 items.forEach(x=>x.open=open);this.textContent=(open?'Collapse':'Expand')+' all thinking';
};
document.getElementById('side').onclick=function(){
 const items=[...document.querySelectorAll('.sidecall')], hide=this.textContent.startsWith('Hide');
 items.forEach(x=>x.hidden=hide);this.textContent=(hide?'Show':'Hide')+' SDK side-calls';
};
window.addEventListener('hashchange',()=>{
 const x=document.getElementById(location.hash.slice(1));
 if(x&&x.classList.contains('sidecall')){x.hidden=false;x.open=true;}
});
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", nargs="?", type=Path)
    parser.add_argument("--backfill", type=Path)
    parser.add_argument("--open", action="store_true")
    args = parser.parse_args()
    if bool(args.trace) == bool(args.backfill):
        parser.error("provide a trace or --backfill directory")
    if args.backfill:
        if not args.backfill.is_dir():
            parser.error("backfill directory does not exist")
        paths = sorted(args.backfill.rglob("model-wire-trace.jsonl"))
    else:
        paths = [args.trace]
    for path in paths:
        output = render_trace(path)
        print(output)
        if args.open:
            webbrowser.open(output.resolve().as_uri())


if __name__ == "__main__":
    main()
