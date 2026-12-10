"""v2 investigation agent (M4).

Input is only a problem description and a Scope (env, cluster, services, time window). The
agent sees AWS only through the read-only evidence tools (chaos_pilot/evidence) and only
recommends: fix_planner turns its Findings into at most one allow-listed action, and policy v2
plus a human decide whether anything runs.
"""
