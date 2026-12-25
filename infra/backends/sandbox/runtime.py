"""Docker runtime limits shared by task containers."""
from typing import Any


def runtime_flags(limits: dict[str, Any]) -> list[str]:
    memory_mb = int(limits.get("memory_mb", 4096))
    return [
        "--init", "--network=none", f"--memory={memory_mb}m",
        f"--memory-swap={memory_mb}m", "--cpus", str(limits.get("cpus", 2)),
        "--pids-limit", str(limits.get("pids_limit", 256)),
        "--ulimit", "nofile=1024:2048", "--ulimit", "core=0",
        "--tmpfs", f"/tmp:rw,exec,nosuid,nodev,size={int(limits.get('tmp_mb', 512))}m",
    ]