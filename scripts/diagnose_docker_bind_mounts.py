"""Compare Docker bind mounts of reused and fresh host directories.

Example:
    python scripts/diagnose_docker_bind_mounts.py \
        --image python:3.12 \
        --base "$HOME/Desktop" \
        --base "$HOME/Developer"

The selected image must already be present locally. Each base gets a temporary
probe directory that is removed after the run.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import tempfile
from pathlib import Path


def _read_marker(image: str, source: Path, expected: str) -> dict[str, object]:
    command = [
        "docker", "run", "--pull=never", "--rm", "--network=none",
        "--mount", f"type=bind,src={source.resolve()},dst=/probe,readonly",
        image, "python", "-c", "from pathlib import Path; print(Path('/probe/marker').read_text(), end='')",
    ]
    result = subprocess.run(command, text=True, capture_output=True, check=False)
    return {
        "passed": result.returncode == 0 and result.stdout == expected,
        "returncode": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "host_path_exists_after_run": source.exists(),
        "expected_marker": expected,
    }


def _run_strategy(image: str, root: Path, strategy: str, iterations: int) -> list[dict[str, object]]:
    results = []
    reused_path = root / "reused"
    for iteration in range(1, iterations + 1):
        if strategy == "reused":
            source = reused_path
            if source.exists():
                shutil.rmtree(source)
        else:
            source = root / f"unique-{iteration:02d}"
        source.mkdir()
        marker = f"{strategy}-{iteration}"
        (source / "marker").write_text(marker, encoding="utf-8")
        result = _read_marker(image, source, marker)
        result.update({"strategy": strategy, "iteration": iteration, "source": str(source)})
        results.append(result)
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="locally available image with Python 3")
    parser.add_argument(
        "--base", action="append", required=True,
        help="host directory under which to create a temporary probe (repeat to compare locations)",
    )
    parser.add_argument("--iterations", type=int, default=20)
    args = parser.parse_args()
    if args.iterations < 1:
        parser.error("--iterations must be positive")

    all_results = []
    for raw_base in args.base:
        base = Path(raw_base).expanduser().resolve()
        if not base.is_dir():
            parser.error(f"probe base must be an existing directory: {base}")
        root = Path(tempfile.mkdtemp(prefix=".taskforge-bind-probe-", dir=base))
        try:
            for strategy in ("reused", "unique"):
                all_results.extend(_run_strategy(args.image, root, strategy, args.iterations))
        finally:
            shutil.rmtree(root, ignore_errors=True)

    failures = [result for result in all_results if not result["passed"]]
    for result in all_results:
        if not result["passed"]:
            print(
                f"FAIL {result['strategy']} #{result['iteration']} at {result['source']} "
                f"(exit {result['returncode']}): {result['stderr'].strip() or result['stdout'].strip()}"
            )
    for base in args.base:
        base_path = Path(base).expanduser().resolve()
        base_results = [item for item in all_results if str(item["source"]).startswith(str(base_path))]
        passed = sum(bool(item["passed"]) for item in base_results)
        print(f"{base_path}: {passed}/{len(base_results)} mounts passed")
    print(f"Total: {len(failures)} failures across {len(all_results)} mounts")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
