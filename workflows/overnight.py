"""Run the full TaskForge campaign while macOS caffeinate keeps the laptop awake."""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run Stages A-G, H, I, and J under macOS caffeinate."
    )
    parser.add_argument("--count", type=int, default=1, help="number of full A-G-H-I-J runs to perform (default: 1)")
    parser.add_argument("--output", type=Path, help="run directory; defaults to full_run_YYYYMMDD_HHMMSS in the project")
    parser.add_argument("--baseline-config", type=Path, help="deprecated compatibility option; Stage E ignores it")
    parser.add_argument("--hide-artifacts", action="store_true", help="hide idea/spec contents in terminal progress")
    args = parser.parse_args()

    load_dotenv(PROJECT_ROOT / ".env", override=False)
    missing = []
    for name in ("GITHUB_TOKEN", "TASKFORGE_REFERENCE_CATALOG"):
        if not os.environ.get(name):
            missing.append(name)
    if not (os.environ.get("GLM_API_KEY") or os.environ.get("ZAI_API_KEY")):
        missing.append("GLM_API_KEY or ZAI_API_KEY")
    if missing:
        parser.error("missing required .env/shell setting(s): " + ", ".join(missing) + "; secret values are not displayed")
    if args.count < 1:
        parser.error("--count must be positive")

    caffeinate = shutil.which("caffeinate")
    if caffeinate is None:
        parser.error("macOS caffeinate was not found; this overnight command requires macOS")

    if args.output is None:
        base = PROJECT_ROOT / datetime.now().strftime("full_run_%Y%m%d_%H%M%S")
        output = base
        suffix = 1
        while output.exists():
            output = base.with_name(f"{base.name}_{suffix:02d}")
            suffix += 1
    else:
        output = args.output.expanduser()
        if not output.is_absolute():
            output = PROJECT_ROOT / output
        output = output.resolve()
        if output.exists():
            parser.error(f"output path already exists; choose a new path: {output}")
    mcp_config = PROJECT_ROOT / "config" / "github-referencetask-mcp-servers.json"
    if not mcp_config.is_file():
        parser.error(f"missing Stage B MCP config: {mcp_config}")

    command = [
        sys.executable, "-u", "-m", "cli",
        "--complete",
        "--mcp-config", str(mcp_config),
        "--count", str(args.count),
        "--output", str(output),
        "--tracker-workbook", str(PROJECT_ROOT / "taskforge-run-tracker.xlsx"),
        "--experience-memory", str(PROJECT_ROOT / "memory" / "experience_cards.jsonl"),
    ]
    if args.baseline_config:
        baseline = args.baseline_config.expanduser()
        if not baseline.is_absolute():
            baseline = PROJECT_ROOT / baseline
        command.extend(["--baseline-config", str(baseline.resolve())])
    if args.hide_artifacts:
        command.append("--hide-artifacts")

    print(f"TaskForge overnight campaign: target={args.count}", flush=True)
    print(f"Stages: A-G, H task-package generation, I refinement, and J experience-card creation.", flush=True)
    print(f"Run output: {output}", flush=True)
    print(f"Stage time and cost log: {PROJECT_ROOT / 'taskforge-run-tracker.xlsx'}", flush=True)
    print("macOS caffeinate will keep the system awake until this campaign exits. Keep the laptop connected to power and the lid open.", flush=True)
    try:
        completed = subprocess.run([caffeinate, "-dimsu", *command], cwd=PROJECT_ROOT, check=False)
    except KeyboardInterrupt:
        raise SystemExit(130)
    raise SystemExit(completed.returncode)


if __name__ == "__main__":
    main()
