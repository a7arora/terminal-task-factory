"""Confined execution environments for agent backends."""

from .docker import DockerSandbox

__all__ = ["DockerSandbox"]
