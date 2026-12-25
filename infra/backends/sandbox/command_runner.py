"""Process supervision executed inside the task container."""
import os
import signal
import subprocess
import sys
import time


def signal_group(pid: int, sig: int) -> bool:
    try:
        os.killpg(pid, sig)
        return True
    except ProcessLookupError:
        return False


def cleanup_group(pid: int) -> None:
    if not signal_group(pid, signal.SIGTERM):
        return
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline:
        if not signal_group(pid, 0):
            return
        time.sleep(0.05)
    signal_group(pid, signal.SIGKILL)


def main() -> int:
    limit, persistent, command = sys.argv[1:]
    # A new session also creates a process group with the child's PID.
    process = subprocess.Popen(["/bin/sh", "-lc", command], start_new_session=True)
    timed_out = False
    try:
        try:
            code = process.wait(timeout=int(limit))
        except subprocess.TimeoutExpired:
            timed_out = True
            code = 124
    finally:
        if timed_out or persistent != "1":
            cleanup_group(process.pid)
        if process.poll() is None:
            process.wait()
    if timed_out:
        print("command timed out; process group terminated", file=sys.stderr)
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(main())
