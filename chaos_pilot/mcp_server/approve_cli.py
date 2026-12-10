"""Owner-only dev CLI to approve or reject MCP approval requests (stand-in for the dashboard).

    python -m chaos_pilot.mcp_server.approve_cli list [--all]
    python -m chaos_pilot.mcp_server.approve_cli approve <request_id>
    python -m chaos_pilot.mcp_server.approve_cli reject <request_id>

It reads the same chaos-pilot.yaml / CHAOS_PILOT_DATA_DIR as the MCP server, so both use one
approvals file. `approve` prints the one-time approval value in this terminal only. Give it
to the MCP client yourself; it is never stored (only its hash) and never logged. Approve and
reject are written to the audit log with your OS user name and the time.
"""
import argparse
import getpass
import sys

from chaos_pilot.audit.log import AuditLog
from chaos_pilot.core.config import ConfigError, load_config, v2_enabled
from chaos_pilot.mcp_server.approvals import ApprovalError, ApprovalStore


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m chaos_pilot.mcp_server.approve_cli",
        description="Approve or reject Chaos-Pilot MCP approval requests.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    lister = sub.add_parser("list", help="show pending requests")
    lister.add_argument("--all", action="store_true", help="include closed requests")
    for name in ("approve", "reject"):
        cmd = sub.add_parser(name, help=f"{name} a pending request")
        cmd.add_argument("request_id")
    return parser


def main(argv: list[str] | None = None, *, out=None, err=None) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    args = build_parser().parse_args(argv)
    if not v2_enabled():
        print("approve_cli: CHAOS_PILOT_V2 is not 'true'; the MCP approvals are v2-only.", file=err)
        return 2
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"approve_cli: invalid config: {exc}", file=err)
        return 2
    store = ApprovalStore(config.data_dir, audit=AuditLog(config.audit_log_path))
    actor = getpass.getuser()

    try:
        if args.command == "list":
            rows = store.list(include_closed=args.all)
            if not rows:
                print("No pending approval requests." if not args.all else "No requests.", file=out)
            for r in rows:
                print(f"{r['request_id']}  {r['status']:<9} expires {r['expires_at']}  {r['summary']}",
                      file=out)
            return 0
        if args.command == "approve":
            token, expires = store.approve(args.request_id, actor)
            print(f"Approved request {args.request_id} as {actor}.", file=out)
            print(f"One-time approval value (use once, expires {expires}):", file=out)
            print(token, file=out)
            return 0
        store.reject(args.request_id, actor)
        print(f"Rejected request {args.request_id} as {actor}.", file=out)
        return 0
    except ApprovalError as exc:
        print(f"approve_cli: {exc}", file=err)
        return 1


if __name__ == "__main__":
    sys.exit(main())
