# Chaos-Pilot MCP server

Status: **M6b, with a demo and a real backend** (11 Dec 2026). The tools, the safety checks
and the approval flow are the same for both backends. Choose the backend with
`CHAOS_PILOT_MCP_BACKEND`:

| `CHAOS_PILOT_MCP_BACKEND` | Backend | What happens |
|---|---|---|
| `demo` (default) | `DemoService` (`demo_backend.py`) | A few scripted ShopEase stories. No AWS, no LLM. "Applying" a fix only records it in memory. |
| `real` | `RealService` (`real_backend.py`) | The M4 agent investigates with read-only AWS evidence and the Claude API. Pipeline v2 (M5) plans the fix and asks for approval. After a human approves, `apply_fix` **changes AWS**. |

Every result carries `"backend": "demo"` or `"backend": "real"`.

> **Never run against real AWS or the real Claude API yet.** All real-backend behaviour is
> tested with a scripted LLM and stubbed AWS. See "Owner checks" in `docs/v2/AGENT.md` and
> the final report for the order to check it in.

## What it does

Chaos-Pilot shows an MCP client (Claude Code, Cursor, MCP Inspector) a few high-level tools.
The fine-grained evidence tools stay internal to the agent.

| Tool | Changes anything? | Approval |
|---|---|---|
| `investigate(problem, services?)` | No (opens an incident record) | none |
| `get_incident(incident_id)` | No | none |
| `propose_fix(incident_id)` | No. Returns action, target, env, rationale, undo plan, **policy v2 verdict** and rehearsal result (`not_run` until M8) | none |
| `verify_recovery(incident_id)` | No (one pass of the recovery checks) | none |
| `list_regression_tests()` | No | none |
| `apply_fix(incident_id)` | **Yes** | needed unless `rules.yaml` makes the action AUTO (never in prod) |
| `run_regression_tests(service?)` | Yes (staging) | **always**. The real backend has none until M9. |
| `run_chaos_experiment(fault, target)` | **Yes** (staging/sandbox only) | **always**. The real backend has none until M7. |

Resources:
- `incident://{incident_id}`: markdown report; the real backend includes LLM token usage.
- `postmortem://{incident_id}`: markdown, including token usage in the "Cost" section.
- `audit://recent`: the last 50 audit entries, already redacted.

All tools return structured results (Pydantic models, i.e. `structured_content`).

**Wait time (real backend).**
- `investigate` returns when the agent has finished, often **1–3 minutes**. The budget is
  `agent.max_seconds`, 180 s by default.
- `apply_fix` waits up to 60 s for the change itself. Recovery checks keep running in the
  background (default 3 min hold, up to 10 min). Follow them with `get_incident` or
  `verify_recovery`.

## Safety checks (server side, on every changing call)

`chaos_pilot/mcp_server/guards.py` runs these checks in order:

1. **Kill switch** engaged → error, nothing runs. This is the shared file kill switch, so
   the dashboard can stop the MCP server's work.
2. **Policy v2** (`chaos_pilot/policy/v2.py`) decides for (action, target, env).
   - DENY or ESCALATE → status `denied` with the reasons.
   - For chaos and regression runs, this step instead checks that the fault is one the
     backend knows and that every target is in `chaos.targets` in `chaos-pilot.yaml`, in a
     staging/sandbox environment. These always need approval.
3. **Dry-run** (`dry_run: true` or `CHAOS_PILOT_DRY_RUN=true`) → status `dry_run` with the
   exact call that would be made. No approval is requested or used.
4. **Approval**, looked up by the exact planned call:
   - none, or expired → a new pending request, status `awaiting_approval`;
   - pending → the same request again;
   - rejected → status `rejected` once, then a new request on the next call;
   - already used → refused for a fix ("already applied"), a new request for a chaos or
     regression run;
   - approvals file missing, unreadable or corrupt → refused (fail closed).
5. **Re-check** the kill switch, the backend's plan and policy, right before acting.
6. **Consume** the approval atomically (only one caller can win), call the backend through
   `audit.perform()`, and record the action for the blast-radius limits.

## Approvals: nothing to pass, nothing to leak (M5)

M6a used a one-time approval *value* that the user typed back into the chat. It went
through the LLM conversation. **That value is gone.**

- A changing call opens a **request bound to the whole planned call**: a sha256 over the
  incident, action, target, cluster, env, parameters and API call.
- A **human approves or rejects it outside the conversation**: in the dashboard
  (`/v2#approvals`, or the Approve button on the incident) or with the approve CLI.
- The client then **calls the same tool again with the same arguments**. The approval is
  consumed once, for exactly that call. If the proposal changed, the approval does not
  match and a new request opens.
- **No tool takes or returns an approval value.** Nothing about an approval can be supplied,
  guessed or repeated by the model.
- Timing: a request expires 15 minutes after it was created, and an approval 15 minutes
  after it was given.
- Storage: `<data dir>/approvals.json` (mode 0600), shared by the dashboard, the MCP server
  and the CLI through a file lock and atomic replace.
- **Fail closed:** once that file has existed, a missing, unreadable or corrupt file means
  nothing counts as approved. This is logged, and the dashboard shows it.
- The dashboard-origin pipeline and the MCP layer use the **same binding**, so there is one
  request per fix, whichever side opened the incident.

**Approve CLI** (same as the dashboard's Approvals page):

```bash
export CHAOS_PILOT_V2=true
.venv/bin/python -m chaos_pilot.mcp_server.approve_cli list            # pending requests
.venv/bin/python -m chaos_pilot.mcp_server.approve_cli approve <id>    # approves; nothing to copy
.venv/bin/python -m chaos_pilot.mcp_server.approve_cli reject  <id>
```

Run it with the same `CHAOS_PILOT_CONFIG` and `CHAOS_PILOT_DATA_DIR` as the server. Approve
and reject are written to the audit log with your OS user name and the time.

## Setup

Needs:
- the repo's Python 3.12 venv (see `projectcontext.md` §5);
- `CHAOS_PILOT_V2=true`. Without it the server refuses to start and explains why on stderr.

It talks MCP over **stdio**, so it never prints to stdout; logs go to stderr.

### Claude Code (demo backend)

```bash
cd /home/nsurati/chaos-pilot
claude mcp add chaos-pilot -e CHAOS_PILOT_V2=true \
  -e CHAOS_PILOT_DATA_DIR=/home/nsurati/chaos-pilot/.chaos-pilot \
  -- /home/nsurati/chaos-pilot/.venv/bin/python -m chaos_pilot.mcp_server.server
```

### Claude Code (real backend)

```bash
claude mcp add chaos-pilot-real -e CHAOS_PILOT_V2=true -e CHAOS_PILOT_MCP_BACKEND=real \
  -e CHAOS_PILOT_DATA_DIR=/home/nsurati/chaos-pilot/.chaos-pilot \
  -e CHAOS_PILOT_CONFIG=/home/nsurati/chaos-pilot/chaos-pilot.yaml \
  -e AWS_PROFILE=<read-only profile> \
  -- /home/nsurati/chaos-pilot/.venv/bin/python -m chaos_pilot.mcp_server.server
```

It needs:
- Anthropic credentials (`ant auth login` or `ANTHROPIC_API_KEY`);
- AWS credentials. Evidence reads are read-only, but `apply_fix` uses the same credentials
  for the change (see Known limits).

Use the **same `CHAOS_PILOT_DATA_DIR` and `CHAOS_PILOT_CONFIG` for the dashboard**, so all
three share the kill switch, approvals and incidents.

Then in Claude Code: `/mcp` should list the server with 8 tools. Try *"Use chaos-pilot to
investigate: customers say checkout keeps failing since this morning."*

### MCP Inspector

```bash
cd /home/nsurati/chaos-pilot
npx @modelcontextprotocol/inspector -e CHAOS_PILOT_V2=true \
  .venv/bin/python -m chaos_pilot.mcp_server.server
```

## Known limits (M6b)

- **Remediation uses the process's own AWS credentials**, not a separate narrowly scoped
  remediate role.
- **Policy blast-radius counters are per process.** The dashboard and the MCP server each
  count their own actions; a restart resets them. Approvals, the kill switch, incidents and
  the audit log are on disk and shared.
- **No rehearsal** (`rehearsal.status = "not_run"`) until M8.
- **No chaos or regression runs** in the real backend until M7 and M9; they are refused
  cleanly.
- **No MCP progress notifications** during a long `investigate`.
- stdio only; streamable HTTP comes later.

## Files

`chaos_pilot/mcp_server/`:
- `server.py`: tools, resources, audit, `main()`, backend selection;
- `guards.py`, `approvals.py`, `approve_cli.py`;
- `service.py`: the `ChaosPilotService` Protocol;
- `demo_backend.py`, `real_backend.py`, `models.py`.

Tests:
- `tests/test_mcp_server.py`, `tests/test_mcp_approvals.py`, `tests/test_mcp_blindness.py`;
- `tests/pipeline_v2/test_mcp_real_backend.py`.
