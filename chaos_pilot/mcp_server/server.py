"""Chaos-Pilot MCP server (v2 only).

build_server(...) wires a ChaosPilotService (today: the scripted DemoService) behind eight
tools and three resources. The safety checks live here, in guards.py, and use the M1 code
(policy v2, kill switch, config, audit log, redaction). Approvals have no value to pass: a
changing call opens a request bound to the exact planned call, a human approves it in the
dashboard or approve_cli.py, and the next identical call consumes it (v2 M5). Nothing about an
approval can be supplied, guessed or leaked through the conversation.

Every tool call writes exactly one "mcp_tool_call" audit event (tool, redacted arguments,
status, approval requested/consumed, policy verdict, refusal reason).

Backend: CHAOS_PILOT_MCP_BACKEND=demo (default, canned data) or real (agent + pipeline v2).

Run over stdio:  CHAOS_PILOT_V2=true python -m chaos_pilot.mcp_server.server
Nothing may be printed to stdout (that is the protocol channel); logs go to stderr.
"""
import json
import logging
import sys
from typing import Any, Callable

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ResourceNotFoundError, ToolError
from mcp.types import ToolAnnotations

from chaos_pilot.audit.log import EventType
from chaos_pilot.mcp_server.approvals import ApprovalStore
from chaos_pilot.mcp_server.guards import Guards
from chaos_pilot.mcp_server.models import (
    ActionResult,
    FixProposal,
    IncidentReport,
    InvestigateResult,
    RecoveryResult,
    RegressionTestList,
)
from chaos_pilot.mcp_server.service import ChaosPilotService, NothingToFix, UnknownIncident

logger = logging.getLogger("chaos_pilot.mcp_server")

SERVER_NAME = "chaos-pilot"
AUDIT_RECENT = 50
ACTOR = "mcp_client"

INSTRUCTIONS = (
    "Chaos-Pilot investigates problems in the ShopEase services and proposes fixes. "
    "Start with investigate(problem). Read-only tools never change anything. apply_fix, "
    "run_regression_tests and run_chaos_experiment usually need a human's approval: the "
    "first call returns awaiting_approval with a request id. Ask the user to approve that "
    "request in the Chaos-Pilot dashboard (or the approve CLI), then call the same tool "
    "again with the same arguments. There is no approval value to ask for or pass."
)

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                            idempotent_hint=True, open_world_hint=False)
READ_ONLY_NEW_RECORD = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                                       idempotent_hint=False, open_world_hint=False)
CHANGES_STAGING = ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                  idempotent_hint=False, open_world_hint=True)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True,
                              idempotent_hint=False, open_world_hint=True)

UNKNOWN_INCIDENT = "Unknown incident '{id}'. Call investigate(problem) first to open one."


def _audit_args(args: dict) -> dict:
    """Arguments as audited (the audit log redacts them again)."""
    return dict(args)


def build_server(
    backend: ChaosPilotService,
    safety,
    kill_switch,
    approvals: ApprovalStore,
) -> MCPServer:
    """safety is core.config.V2Safety (config, policy v2, action history, audit log)."""
    audit = safety.audit
    guards = Guards(backend, safety, kill_switch, approvals)
    server = MCPServer(SERVER_NAME, instructions=INSTRUCTIONS)

    def call(tool: str, args: dict, fn: Callable[[], Any]):
        """Run one tool body and write exactly one audit event for it."""
        payload: dict[str, Any] = {"tool": tool, "args": _audit_args(args),
                                   "backend": backend.name}
        try:
            result = fn()
        except UnknownIncident as exc:
            message = UNKNOWN_INCIDENT.format(id=exc.incident_id)
            audit.record(ACTOR, EventType.MCP_TOOL_CALL,
                         {**payload, "status": "error", "error": message})
            raise ToolError(message) from exc
        except NothingToFix as exc:
            audit.record(ACTOR, EventType.MCP_TOOL_CALL,
                         {**payload, "status": "error", "error": str(exc)})
            raise ToolError(str(exc)) from exc
        except ToolError as exc:
            audit.record(ACTOR, EventType.MCP_TOOL_CALL,
                         {**payload, "status": "refused", "error": str(exc)})
            raise
        except Exception as exc:
            logger.exception("MCP tool %s failed", tool)
            audit.record(ACTOR, EventType.MCP_TOOL_CALL,
                         {**payload, "status": "error", "error": type(exc).__name__})
            raise ToolError(f"{tool} failed with an internal error; nothing more was run.") from exc
        status = getattr(result, "status", "ok")
        payload["status"] = status
        if isinstance(result, ActionResult):
            payload.update(
                incident_id=result.incident_id,
                target=result.target,
                env=result.env,
                action=result.action,
                policy=result.policy.model_dump() if result.policy else None,
                reasons=result.reasons,
                approval_requested=status == "awaiting_approval",
                approval_request_id=result.request_id,
                approval_consumed=status == "executed" and result.request_id is not None,
            )
        elif isinstance(result, FixProposal):
            payload["policy"] = result.policy.model_dump()
        audit.record(ACTOR, EventType.MCP_TOOL_CALL, payload)
        return result

    # ---- read-only tools -------------------------------------------------------------------

    @server.tool(
        annotations=READ_ONLY_NEW_RECORD,
        description=(
            "Investigate a problem described in plain words (e.g. 'checkout keeps failing "
            "since 10 AM'). Optionally name services to look at. Reads data only; opens an "
            "incident and returns its id, root cause, evidence, ruled-out ideas, confidence, "
            "customer impact and whether no fault was found. No approval needed."
        ),
    )
    def investigate(problem: str, services: list[str] | None = None) -> InvestigateResult:
        if not problem or not problem.strip():
            raise ToolError("Describe the problem in a few words, e.g. 'checkout keeps failing'.")
        return call("investigate", {"problem": problem, "services": services},
                    lambda: backend.investigate(problem.strip(), services))

    @server.tool(
        annotations=READ_ONLY,
        description="Get the full report of an incident by id. Read-only, no approval needed.",
    )
    def get_incident(incident_id: str) -> IncidentReport:
        return call("get_incident", {"incident_id": incident_id},
                    lambda: backend.get_incident(incident_id))

    @server.tool(
        annotations=READ_ONLY,
        description=(
            "Propose a fix for an incident: the action, target, environment, reason, undo "
            "plan, the policy verdict and the rehearsal result. Changes nothing. "
            "No approval needed to propose; applying it usually needs one."
        ),
    )
    def propose_fix(incident_id: str) -> FixProposal:
        def run():
            plan = backend.plan_fix(incident_id)
            decision = guards.policy_decision(plan)
            verdict = decision.decision.value
            rule = {
                "AUTO": "Policy allows this without approval.",
                "HUMAN_APPROVAL": "apply_fix needs a human to approve the request it opens.",
                "DENY": "Policy refuses this action; apply_fix will not run it.",
                "ESCALATE": "A human must take over; apply_fix will not run anything.",
            }[verdict]
            return FixProposal(
                incident_id=incident_id,
                action=plan.action,
                target=plan.service,
                env=plan.env,
                params=plan.params,
                rationale=plan.rationale,
                undo_plan=plan.undo_plan,
                policy={"decision": verdict, "reasons": list(decision.reasons)},
                rehearsal={"status": "not_run", "reason": f"{backend.name} backend"},
                approval_rule=rule,
                backend=backend.name,
            )
        return call("propose_fix", {"incident_id": incident_id}, run)

    @server.tool(
        annotations=READ_ONLY,
        description="Re-run the recovery checks for an incident and report pass/fail for each. "
                    "Read-only, no approval needed.",
    )
    def verify_recovery(incident_id: str) -> RecoveryResult:
        return call("verify_recovery", {"incident_id": incident_id},
                    lambda: backend.verify_recovery(incident_id))

    @server.tool(
        annotations=READ_ONLY,
        description="List the saved regression tests and their last result. Read-only.",
    )
    def list_regression_tests() -> RegressionTestList:
        return call("list_regression_tests", {},
                    lambda: RegressionTestList(tests=backend.list_regression_tests(),
                                               backend=backend.name))

    # ---- changing tools --------------------------------------------------------------------

    @server.tool(
        annotations=DESTRUCTIVE,
        description=(
            "Apply the proposed fix for an incident. Changes infrastructure. Needs a human's "
            "approval unless policy allows it automatically (never in prod): the first call "
            "returns awaiting_approval with a request id; ask the user to approve it in the "
            "dashboard, then call apply_fix again. The kill switch and policy are checked on "
            "every call; an approval works once, for exactly this fix."
        ),
    )
    def apply_fix(incident_id: str) -> ActionResult:
        return call("apply_fix", {"incident_id": incident_id},
                    lambda: guards.apply_fix(incident_id))

    @server.tool(
        annotations=CHANGES_STAGING,
        description=(
            "Run the regression tests in staging, for one service or all. Always needs a "
            "human's approval: the first call returns awaiting_approval with a request id; "
            "after the user approves it in the dashboard, call again with the same arguments."
        ),
    )
    def run_regression_tests(service: str | None = None) -> ActionResult:
        return call("run_regression_tests", {"service": service},
                    lambda: guards.run_regression_tests(service))

    @server.tool(
        annotations=DESTRUCTIVE,
        description=(
            "Run a chaos experiment on a configured staging or sandbox target "
            "('env/service' or a service name). Never production. Always needs a human's "
            "approval: the first call returns awaiting_approval with a request id; after the "
            "user approves it in the dashboard, call again with the same arguments. Faults: "
            + (", ".join(backend.chaos_faults()) or "none in this backend") + "."
        ),
    )
    def run_chaos_experiment(fault: str, target: str) -> ActionResult:
        return call("run_chaos_experiment", {"fault": fault, "target": target},
                    lambda: guards.run_chaos_experiment(fault, target))

    # ---- resources -------------------------------------------------------------------------

    def _read(render: Callable[[str], str], incident_id: str) -> str:
        try:
            return render(incident_id)
        except UnknownIncident as exc:
            raise ResourceNotFoundError(UNKNOWN_INCIDENT.format(id=incident_id)) from exc

    @server.resource("incident://{incident_id}", mime_type="text/markdown",
                     description="Incident report (markdown).")
    def incident_report(incident_id: str) -> str:
        return _read(backend.render_report, incident_id)

    @server.resource("postmortem://{incident_id}", mime_type="text/markdown",
                     description="Postmortem draft (markdown).")
    def postmortem(incident_id: str) -> str:
        return _read(backend.render_postmortem, incident_id)

    @server.resource("audit://recent", mime_type="application/json",
                     description=f"The last {AUDIT_RECENT} audit log entries (already redacted).")
    def audit_recent() -> str:
        return json.dumps(audit.read()[-AUDIT_RECENT:], indent=2, default=str)

    return server


def _stderr(message: str) -> None:
    print(message, file=sys.stderr)


BACKENDS = ("demo", "real")


def selected_backend() -> str:
    import os
    return os.getenv("CHAOS_PILOT_MCP_BACKEND", "demo").strip().lower() or "demo"


def build_components(backend_name: str, config_path=None):
    """(service, safety, kill_switch, approvals) for a backend. Both use the shared file
    kill switch and approvals in the data dir; the real one also the incident store and
    pipeline v2."""
    if backend_name == "real":
        from chaos_pilot.core.v2_runtime import build_v2_runtime
        from chaos_pilot.mcp_server.real_backend import RealService
        runtime = build_v2_runtime(config_path)
        return RealService(runtime), runtime.safety, runtime.kill_switch, runtime.approvals
    from chaos_pilot.core.config import build_v2_safety, load_config
    from chaos_pilot.core.killswitch import FileKillSwitch
    from chaos_pilot.mcp_server.demo_backend import DemoService
    kill_switch = FileKillSwitch(load_config(config_path).data_dir)
    safety = build_v2_safety(kill_switch=kill_switch, config_path=config_path)
    approvals = ApprovalStore(safety.config.data_dir, audit=safety.audit)
    return DemoService(), safety, kill_switch, approvals


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    from chaos_pilot.core.config import ConfigError, v2_enabled
    from chaos_pilot.policy.v2 import PolicyConfigError

    if not v2_enabled():
        _stderr("chaos-pilot MCP server: refusing to start because CHAOS_PILOT_V2 is not 'true'. "
                "The MCP server is v2-only. Set CHAOS_PILOT_V2=true (e.g. "
                "`claude mcp add chaos-pilot -e CHAOS_PILOT_V2=true -- ...`).")
        return 2
    backend_name = selected_backend()
    if backend_name not in BACKENDS:
        _stderr(f"chaos-pilot MCP server: CHAOS_PILOT_MCP_BACKEND must be one of "
                f"{', '.join(BACKENDS)}, got {backend_name!r}.")
        return 2
    try:
        service, safety, kill_switch, approvals = build_components(backend_name)
    except (ConfigError, PolicyConfigError) as exc:
        _stderr(f"chaos-pilot MCP server: refusing to start, invalid v2 config: {exc}")
        return 2
    if backend_name == "demo":
        logger.warning("Using the DEMO backend: canned incidents, nothing real is read or changed.")
    else:
        logger.warning("Using the REAL backend: investigations read AWS and call the Claude API; "
                       "fixes change AWS after a human approves them.")
    logger.info("Data dir: %s (audit log, approvals, kill switch, incidents)",
                safety.config.data_dir.resolve())
    build_server(service, safety, kill_switch, approvals).run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
