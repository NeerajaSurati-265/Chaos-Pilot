"""Loads every evidence tool into REGISTRY. M4 uses REGISTRY.tool_definitions() and
run_tool(name, args, scope, aws=ReadOnlyAws(scope.region), audit=...)."""
from chaos_pilot.evidence import alb, cloudtrail, ecs, logs, metrics, network  # noqa: F401
from chaos_pilot.evidence.registry import REGISTRY, run_tool  # noqa: F401

__all__ = ["REGISTRY", "run_tool"]
