"""Replay Stage G on saved, non-security Stage F specifications."""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

TASKS = ("ML_Training", "Hardware_CAD")


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def replay(task: str, destination: Path) -> dict:
    from stages.stage_g import review_and_revise_spec, review_solver_information

    source = ROOT / "generated_tasks" / task
    idea = read_json(source / "Stage D" / "accepted-idea.json")
    preflight = read_json(source / "Stage E" / "preflight.json")
    spec = read_json(source / "Stage F" / "task-spec.json")
    run = read_json(source / "run.json")
    calibration = run.get("calibration_version", "v1")
    if calibration == "baseline":
        calibration = None
    destination.mkdir(parents=True, exist_ok=True)

    def progress(event):
        print(f"[{task}] {event}", flush=True)

    reviews = {"spec": [], "information": []}
    for kind, reviewer in (("spec", review_and_revise_spec), ("information", review_solver_information)):
        for number in range(1, 4):
            folder = destination / f"{kind}-{number}"
            print(f"[{task}] Starting {kind} reviewer {number}", flush=True)
            kwargs = {"calibration_version": calibration} if kind == "spec" else {}
            revised, review, metadata, _ = reviewer(
                None, idea, preflight, spec, folder / "agent-session", progress, **kwargs
            )
            write_json(folder / "task-spec.json", revised)
            write_json(folder / "review.json", review)
            write_json(folder / "provenance.json", metadata)
            decision = review.get("decision")
            reviews[kind].append({"decision": decision, "repair_used": bool(metadata.get("json_repair_agent"))})
            print(f"[{task}] {kind} reviewer {number}: {decision}", flush=True)
            spec = revised
            if decision in ("clarification_required", "restart_idea"):
                write_json(destination / "review-rounds.json", reviews)
                return {"status": "review_blocked", "decision": decision, "reviews": reviews}
            if decision == "approved":
                break
    status = "approved" if reviews["information"][-1]["decision"] == "approved" else "review_limit"
    write_json(destination / "revised-task-spec.json", spec)
    write_json(destination / "review-rounds.json", reviews)
    return {"status": status, "reviews": reviews}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="New output directory (must not already exist)")
    args = parser.parse_args()
    load_dotenv(ROOT / ".env", override=False)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    output = (args.output or ROOT / "output" / f"stage-g-replay-{stamp}").resolve()
    output.mkdir(parents=True, exist_ok=False)
    print(f"Stage G replay output: {output}", flush=True)
    results = {}
    for task in TASKS:
        started = time.monotonic()
        print(f"\n=== {task} ===", flush=True)
        try:
            result = replay(task, output / task)
        except Exception as exc:
            result = {"status": "failed", "error_type": type(exc).__name__, "error": str(exc)}
        result["elapsed_seconds"] = round(time.monotonic() - started, 1)
        results[task] = result
        write_json(output / "summary.json", results)
        print(f"[{task}] {json.dumps(result, ensure_ascii=False)}", flush=True)
    print(f"\nSummary: {output / 'summary.json'}", flush=True)
    return int(any(result["status"] != "approved" for result in results.values()))


if __name__ == "__main__":
    raise SystemExit(main())
