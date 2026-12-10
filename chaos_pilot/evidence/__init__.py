"""Read-only evidence for the v2 investigation agent (M3).

- redact.py: secret/PII redaction (M1), used on every evidence result and by the audit log.
- registry.py, client.py, scope.py: the tool registry, the read-only AWS wrapper, the scope.
- ecs.py, logs.py, metrics.py, alb.py, network.py, cloudtrail.py: the tools.

Import chaos_pilot.evidence.tools to load every tool into REGISTRY. This package __init__
stays light because the audit log imports evidence.redact.
"""
