# Chaos-Pilot MCP server

Status: **M6a, a server shell with a demo backend** (11 Dec 2026). The tools, the safety
checks and the approval flow are real. The incidents, findings and fixes behind them are
**canned demo data**.

> **Demo backend warning.** Today the server answers from `DemoService`
> (`chaos_pilot/mcp_server/demo_backend.py`): a few scripted ShopEase stories, with no AWS
> calls and no LLM. "Applying" a fix or running a chaos experiment only records it in memory.
> Nothing real changes. Every result carries `"backend": "demo"`. A real backend (the agent
> from M4 plus pipeline v2 from M5) will replace it behind the same `ChaosPilotService`
> interface, and the MCP tools will not change.

## What it does

Chaos-Pilot shows an MCP client (Claude Code, Cursor, MCP Inspector) a few high-level tools.
The fine-grained evidence tools stay internal to the agent.

| Tool | Changes anything? | Approval |
|---|---|---|
| `investigate(problem, services?)` | No (opens an incident record) | none |
| `get_incident(incident_id)` | No | none |
| `propose_fix(incident_id)` | No. Returns action, target, env, rationale, undo plan, **policy v2 verdict** and rehearsal result (demo: `not_run`) | none |
| `verify_recovery(incident_id)` | No | none |
| `list_regression_tests()` | No | none |
| `apply_fix(incident_id, approval_token?)` | **Yes** | needed unless `rules.yaml` makes the action AUTO (never in prod) |
| `run_regression_tests(service?, approval_token?)` | Yes (staging) | **always** |
| `run_chaos_experiment(fault, target, approval_token?)` | **Yes** (staging/sandbox only) | **always** |

Resources: `incident://{incident_id}` (markdown report), `postmortem://{incident_id}`
(markdown draft), and `audit://recent` (last 50 audit entries, already redacted).

All tools return structured results (Pydantic models, i.e. `structured_content`).

## Safety checks (server side, on every changing call)

`chaos_pilot/mcp_server/guards.py` runs these checks in order:

1. **Kill switch** engaged → error, nothing runs.
2. **Policy v2** (`chaos_pilot/policy/v2.py`) decides for (action, target, env).
   - DENY or ESCALATE → status `denied` with the reasons.
   - For chaos and regression runs, this step instead checks that the fault is one the
     backend knows and that every target is in `chaos.targets` in `chaos-pilot.yaml`, in a
     staging/sandbox environment. These runs are not remediation actions, so policy v2
     would deny them; instead they always need approval.
3. **Dry-run** (`dry_run: true` or `CHAOS_PILOT_DRY_RUN=true`) → status `dry_run` with the
   exact call that would be made. No approval is requested or used.
4. **Approval.** With no `approval_token`, the server creates a pending request and returns
   `awaiting_approval` with the request id and the approve command. It refuses a value that
   is invalid, expired, already used, rejected, or issued for a different planned call.
5. **Re-check** the kill switch, the backend's plan and policy, right before acting.
6. The server uses up the approval, calls the backend through `audit.perform()`, and records
   the action for the blast-radius limits.

## Approvals

- **Only a human creates an approval value**, outside the MCP conversation. No MCP tool
  issues, lists or returns one.
- The value comes from `secrets.token_urlsafe(32)` and works once. It expires 15 minutes
  after approval, and a pending request expires 15 minutes after it was created.
- It covers **the whole planned call**: a sha256 over the incident, action, target,
  cluster, env, parameters and API call. If the proposal changes after approval, the value
  no longer matches.
- Only its sha256 is stored, in `<data dir>/approvals.json` (mode 0600). The MCP server and
  the CLI share that file through a file lock and atomic replace. The value never goes into
  the audit log: tool arguments are logged with `approval_token_provided: true/false`
  instead.

**Approve CLI** (stand-in for the dashboard Approvals page, which comes in M5):

```bash
export CHAOS_PILOT_V2=true
.venv/bin/python -m chaos_pilot.mcp_server.approve_cli list            # pending requests
.venv/bin/python -m chaos_pilot.mcp_server.approve_cli approve <id>    # prints the value once
.venv/bin/python -m chaos_pilot.mcp_server.approve_cli reject  <id>
```

Run it from the same directory, or with the same `CHAOS_PILOT_CONFIG` and
`CHAOS_PILOT_DATA_DIR`, as the server so both use the same data dir. Approve and reject are
written to the audit log with your OS user name and the time.

## Setup

Needs the repo's Python 3.12 venv (see `projectcontext.md` §5) and `CHAOS_PILOT_V2=true`.
Without the flag, the server refuses to start and explains why on stderr. It talks MCP over
**stdio**, so it never prints to stdout; logs go to stderr.

### Claude Code

```bash
cd /home/nsurati/chaos-pilot
claude mcp add chaos-pilot -e CHAOS_PILOT_V2=true \
  -e CHAOS_PILOT_DATA_DIR=/home/nsurati/chaos-pilot/.chaos-pilot \
  -- /home/nsurati/chaos-pilot/.venv/bin/python -m chaos_pilot.mcp_server.server
```

Setting `CHAOS_PILOT_DATA_DIR` to an absolute path keeps the server and the approve CLI on
the same approvals file, whichever directory Claude Code starts the server from. Without it,
the data dir is `./.chaos-pilot` relative to the server's working directory. To use your own
`chaos-pilot.yaml` (for example with `chaos.targets`), also add
`-e CHAOS_PILOT_CONFIG=/abs/path/chaos-pilot.yaml`.

Then in Claude Code: `/mcp` should list `chaos-pilot` with 8 tools. Try *"Use chaos-pilot to
investigate: customers say checkout keeps failing since this morning."*

### MCP Inspector

```bash
cd /home/nsurati/chaos-pilot
npx @modelcontextprotocol/inspector -e CHAOS_PILOT_V2=true \
  .venv/bin/python -m chaos_pilot.mcp_server.server
```

## Known limits (M6a)

- **The backend is the demo one.** No AWS, no LLM, no rehearsal (`rehearsal.status =
  "not_run"`).
- **The kill switch belongs to the server process and lives in memory.** Engaging the
  dashboard's kill switch does not reach a separately running MCP server. To stop it, stop
  the process (or disable it in `/mcp`). A shared kill switch comes with pipeline v2 (M5).
- Policy blast-radius counters and demo incidents live in memory, so a restart resets them.
  Approvals and the audit log are on disk.
- stdio only; streamable HTTP is later.

## Files

`chaos_pilot/mcp_server/`: `server.py` (tools, resources, audit, `main()`), `guards.py`,
`approvals.py`, `approve_cli.py`, `service.py` (the `ChaosPilotService` Protocol),
`demo_backend.py`, `models.py`. Tests: `tests/test_mcp_server.py`,
`tests/test_mcp_approvals.py`, `tests/test_mcp_blindness.py`.
