"""Run Stage I on the reviewed Smoke 3 package for five minutes of round 1 solver time."""
import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
DEFAULT = ROOT / "generated_tasks/Hardware_Task_Smoke_3"


def stop_worker(proc):
    if proc.poll() is not None:
        return
    os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", type=Path, default=DEFAULT)
    args = parser.parse_args()
    folder = args.folder.resolve()
    status = json.loads((folder / "Stage H/status.json").read_text())
    if status.get("status") not in {"implementation_useable", "implementation_verified"}:
        raise SystemExit("Stage H must have a verified usable package")
    stage_i = folder / "Stage I"
    if stage_i.is_symlink():
        raise SystemExit("Refusing to remove a symlink")
    if stage_i.exists():
        shutil.rmtree(stage_i)

    events = folder / "progress.jsonl"
    offset = events.stat().st_size if events.exists() else 0
    seen = set()
    deadline = None
    worker = ROOT / "scripts/smoke_h_reviewer.py"
    proc = subprocess.Popen(
        [sys.executable, "-u", str(worker), "--folder", str(folder), "--stage-i-worker"],
        cwd=ROOT, start_new_session=True,
    )
    print("Stage I started. Waiting for the first round 1 solver.", flush=True)
    try:
        while proc.poll() is None:
            if events.exists():
                with events.open("rb") as stream:
                    stream.seek(offset)
                    data = stream.read()
                end = data.rfind(b"\n")
                if end >= 0:
                    offset += end + 1
                    for line in data[:end].splitlines():
                        try:
                            event = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if event.get("state") == "started":
                            for index in (1, 2, 3):
                                if event.get("stage") == f"I/round-1/solver-{index}":
                                    seen.add(index)
            if seen and deadline is None:
                deadline = time.monotonic() + 300
                print("First round 1 solver started. Five minute timer begins.", flush=True)
            if deadline is not None and time.monotonic() >= deadline:
                print("Five minutes elapsed. Stopping Stage I; partial results remain.", flush=True)
                stop_worker(proc)
                return
            time.sleep(1)
        raise SystemExit(proc.returncode)
    finally:
        stop_worker(proc)


if __name__ == "__main__":
    main()
