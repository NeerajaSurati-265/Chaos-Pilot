# Chaos-Pilot security: the 6 safety layers

Chaos-Pilot is an AI on-call agent that can look at your AWS account and, with permission,
change it. The design rule is simple: **the AI thinks and proposes; deterministic code and
humans decide and act.** Six independent layers enforce that, so a mistake in one layer
(including the AI being wrong or being tricked) is caught by another.

Status key: **Built** = in the code and covered by tests today. **Partly built** = some of
it exists. **Planned (Mx)** = designed, not written yet; Mx is the milestone in
`docs/v2/PROJECT_CONTEXT_V2.md` section 15.

Last updated: 2026-12-11 (M3: read-only evidence tools; M6a: MCP server shell).

| # | Layer | Status |
|---|---|---|
| 1 | AWS enforces the limits (IAM roles) | **Built** (templates); not yet used by the app |
| 2 | The AI can never act directly (policy engine) | **Built** (v2 engine); used by the MCP server (M6a); wired into the pipeline in M5 |
| 3 | Never touch customer code | **Partly built** |
| 4 | Prompt-injection and data protection | **Partly built** (redaction, on every evidence result since M3) |
| 5 | Chaos safety | **Partly built** (config check + role); guards **Planned (M7)** |
| 6 | Transparency (audit log, dry-run) | **Built** (module); used by the MCP server (M6a); wired into the pipeline in M5 |

---

## Layer 1: AWS itself enforces the limits

Even if every line of Chaos-Pilot's own code were wrong, AWS would still refuse anything
outside these roles. You create them in your own account; Chaos-Pilot only borrows them.

| Role | Required? | What it can do |
|---|---|---|
| `ChaosPilotReadOnly` | yes | Read ECS services/tasks/events, log events, metrics, alarms and alarm history, load balancer and target health, security groups, CloudTrail events. **Nothing that changes anything.** |
| `ChaosPilotRemediate` | optional | Only `ecs:UpdateService` (rollback, restart, bounded scale-up) and `ec2:AuthorizeSecurityGroupIngress` (put back a removed rule), and **only on resources tagged `chaos-pilot:managed=true`**. An explicit Deny blocks `Delete*`, `Terminate*`, all of IAM, S3 writes, DynamoDB and RDS, even if someone later attaches a broader policy. |
| `ChaosPilotChaos` | optional | Fault injection (`ecs:UpdateService`, `ecs:StopTask`, revoke/authorize security group ingress), **only on resources tagged `env=staging` or `env=sandbox`**. Same explicit Deny. |

- **Cross-account:** each role trusts one principal (the identity running Chaos-Pilot) and
  requires an **External ID** on every `sts:AssumeRole`, so a leaked role ARN alone is
  useless. Sessions last at most 1 hour.
- **Local mode:** use your own AWS profile, or point `TrustedPrincipalArn` at your own user.
- **Files:** CloudFormation in `deploy/customer-role/` (`readonly.yaml`, `remediate.yaml`,
  `chaos.yaml`); the same roles as a Terraform module in `terraform/chaos_pilot_roles/`
  (remediate and chaos roles are off unless you set `create_remediate_role` /
  `create_chaos_role`).
- **Tested:** `tests/test_iam_templates.py` pins every granted action, the tag conditions,
  the External ID trust and the explicit Deny, and checks the Terraform module grants the
  same actions. `terraform validate` passes. **Not yet tested:** a real-AWS check that the
  remediate role gets `AccessDenied` on `Delete*` and on untagged resources (owner-run,
  planned with the M10 safety suite).

**Permissions per evidence tool (M3).** The read-only evidence tools
(`chaos_pilot/evidence/`, see `docs/v2/EVIDENCE.md`) use only these calls, all already
granted by `ChaosPilotReadOnly`. No permission was added for M3.

| Tool | IAM actions |
|---|---|
| `list_services`, `get_service_events` | `ecs:DescribeServices` |
| `get_stopped_tasks` | `ecs:ListTasks`, `ecs:DescribeTasks` |
| `get_recent_deployments` | `ecs:DescribeServices`, `ecs:ListTaskDefinitions` |
| `diff_task_definitions` | + `ecs:DescribeTaskDefinition` |
| `get_logs` | `ecs:DescribeServices`, `ecs:DescribeTaskDefinition`, `logs:FilterLogEvents` |
| `get_metrics` | `ecs:DescribeServices`, `cloudwatch:GetMetricData`, `elasticloadbalancing:DescribeTargetGroups` |
| `get_alarm_history` | `ecs:DescribeServices`, `elasticloadbalancing:DescribeTargetGroups`, `cloudwatch:DescribeAlarms`, `cloudwatch:DescribeAlarmHistory` |
| `get_target_health` | `ecs:DescribeServices`, `elasticloadbalancing:DescribeTargetGroups`, `elasticloadbalancing:DescribeTargetHealth` |
| `describe_security_group_rules` | `ecs:DescribeServices`, `ec2:DescribeSecurityGroups` |
| `check_path` | `ecs:DescribeServices`, `ecs:ListTasks`, `ecs:DescribeTasks`, `ecs:DescribeTaskDefinition`, `ec2:DescribeSecurityGroups`, `elasticloadbalancing:DescribeTargetGroups`, `elasticloadbalancing:DescribeLoadBalancers`, `elasticloadbalancing:DescribeListeners` |
| `get_recent_changes` | `ecs:DescribeServices`, `cloudtrail:LookupEvents` |

Code and role are kept in sync by a test: `tests/evidence/test_readonly.py` maps every
operation the evidence code may call to its IAM action and fails if `readonly.yaml` doesn't
grant it. Read-only is also enforced in code, twice:
- `ReadOnlyAws` refuses any operation that isn't an allow-listed
  Describe/List/Get/Filter/Lookup call, before a client exists.
- A static check proves no evidence module reaches AWS any other way.

When AWS refuses a call, the tool returns `AccessDenied` with the missing IAM action as
data.

**Not done yet**
- The app still runs on whatever local credentials it finds; it does not yet assume these
  roles (M5/M6).
- The chaos role lacks `ecs:RegisterTaskDefinition` and `iam:PassRole`, which the
  bad-deployment fault needs. They cannot be limited by resource tag the same way, so they are
  left out until the faults are rebuilt in **M7**.

## Layer 2: the AI can never act directly

The AI's output is only a *proposal*. A deterministic policy engine
(`chaos_pilot/policy/v2.py`) decides, using rules keyed by **action × environment**. It never
sees a scenario or failure category.

What it checks, in order (the first that applies wins):

1. **Kill switch engaged → DENY.** The same switch the dashboard engages.
2. **Unknown environment → DENY.**
3. `escalate_to_human` → hand to a human; nothing runs.
4. **Not on the allow-list → DENY.** Only four actions exist:
   `rollback_to_previous_revision`, `restore_security_group_rule`, `force_new_deployment`,
   `scale_service_up`.
5. **Out-of-bounds parameters → DENY.** `scale_service_up` may add at most 2 tasks and never
   go above 6 tasks in total.
6. **Blast radius exceeded → DENY.** By default at most 1 service changed per incident and
   at most 3 actions per hour. Configurable in `chaos-pilot.yaml`, capped at 3 services and
   10 actions per hour.
7. **Your rules** in `chaos_pilot/policy/rules.yaml`. **Default for every action in every
   environment: HUMAN_APPROVAL.** You may relax a specific (action, environment) pair to AUTO,
   or block it with DENY.
8. AUTO also needs a diagnosis with confidence of at least 0.7; otherwise it drops back to
   human approval. Confidence can only make a decision *more* careful.

**Production can never be AUTO.** A rules file that sets a production environment (tier
`prod`, or named `prod`/`production`, including via `env: "*"`) to AUTO is rejected when
Chaos-Pilot starts. It refuses to start rather than run with an unsafe rule.

- **Tested:** `tests/test_policy_v2.py` and `tests/test_policy_rules_load.py` cover each
  refusal path (non-allow-listed action, scale limits, kill switch, blast radius, unknown
  environment, prod AUTO at load time, low confidence).
- **Not done yet:** the v2 engine is built and validated at startup when
  `CHAOS_PILOT_V2=true`, but the running pipeline still uses the v1 policy until the v2
  pipeline (**M5**). The action history used for the blast radius is in memory, so a restart
  resets it.

**MCP server (M6a).** The MCP server (`chaos_pilot/mcp_server/`, details in
`docs/v2/MCP.md`) runs these checks itself, on the server, before every changing call
(`apply_fix`, `run_regression_tests`, `run_chaos_experiment`), whatever the MCP client
asks:

1. Kill switch engaged → refused, nothing runs.
2. Policy v2 for `(action, target, env)`. DENY → `denied`. Chaos and regression runs are
   not remediation actions: instead of policy they need a known fault and a target listed
   in `chaos.targets` in a staging/sandbox environment, and they **always** need approval.
3. Dry-run → returns the exact planned call; nothing runs and no approval is used.
4. **Human approval.** Without an approval value, the server only creates a pending
   request. **Only a human can approve it**, outside the MCP conversation (today
   `python -m chaos_pilot.mcp_server.approve_cli approve <id>`, the dashboard in M5). No MCP
   tool can issue, list or return an approval value. The value is random
   (`secrets.token_urlsafe(32)`), used once, expires after 15 minutes, and is stored only
   as a sha256 hash. It is bound to the **whole planned call** (incident, action, target,
   env, parameters, API call), so it cannot be reused for a different incident, action or
   changed proposal.
5. Kill switch, plan and policy are re-checked right before the call. Only then does the
   backend run, and the executed action counts towards the blast radius.

- **Tested:** `tests/test_mcp_server.py` and `tests/test_mcp_approvals.py` cover no
  approval → pending request and nothing run; valid approval → runs once, reuse refused;
  expired, other incident, other action, changed proposal and garbage values refused; kill
  switch before and during a call; policy DENY (non-allow-listed action, scale too high,
  blast radius used up); chaos on prod or unlisted targets refused; dry-run; and two
  processes racing to use one approval (exactly one wins).
- **Not done yet:** the backend is a scripted demo (nothing real is changed). The MCP
  server's kill switch is its own in-memory switch, so the dashboard's switch does not
  reach it yet (M5).

## Layer 3: never touch customer code

- Chaos-Pilot has no git integration and no code or IaC editing. It may *suggest* a diff
  in a report, never apply one. It acts only through the allow-listed AWS API actions above.
- It writes files only to its own data directory (`./.chaos-pilot/` by default,
  `CHAOS_PILOT_DATA_DIR` to change it). That directory is gitignored.
- **Planned (M5):** rollbacks only to a task-definition revision that deployment history
  shows reached a healthy steady state; never an invented config.

## Layer 4: prompt-injection and data protection

- **Built:** `chaos_pilot/evidence/redact.py`. `redact()` removes AWS access key IDs,
  secret keys, session tokens, bearer and API tokens, JWTs, passwords (in `key=value`,
  `key: value` and JSON), credentials inside connection strings, email addresses and card
  numbers (checked with the Luhn algorithm, so timestamps and IDs are left alone). It
  returns the cleaned text plus a count per type. It is pure (no side effects) and fast.
  The audit log already runs every payload through it.
- **Tested:** `tests/test_redact.py` plants each kind of secret and checks it is gone, and
  checks that ordinary ECS, ALB and application log lines come out unchanged.
- **Built (M3): redaction on every evidence result.** `run_tool()`
  (`chaos_pilot/evidence/registry.py`) runs `redact_value()` over the whole result (log
  lines, event messages, CloudTrail parameters, AWS error messages) **before** truncating
  it. Cutting first could split a secret, for example half an AWS key, so the pattern no
  longer matches and the other half leaks; a test plants a key across the cut point and
  checks that no piece of it survives.
  - Environment variable values in task definitions are never returned at all, only names.
  - In CloudTrail request parameters, the `value` of every `{name, value}` pair is replaced
    with `[hidden]`.
  - Every result is marked `untrusted: true`.
  - Tested by `tests/evidence/` (planted secrets in logs, env values, CloudTrail
    parameters and error messages).
- **Planned (M4):** tool results are wrapped and labelled as untrusted data in the prompt,
  and the prompt says text in evidence is never an instruction. A test captures every LLM
  request and asserts that planted secrets never appear. Optional Bedrock provider so
  evidence stays in your account.

## Layer 5: chaos safety

- **Built:** `chaos-pilot.yaml` lists which services chaos may touch (`chaos.targets`).
  The default list is empty. A target in a production environment is rejected when the config
  loads. The `ChaosPilotChaos` IAM role only works on `env=staging|sandbox` tagged resources.
- v1 safeguards still apply to v1 experiments: experiments are off unless
  `CHAOS_PILOT_EXPERIMENTS_ENABLED=true`, there is a runtime kill switch, only one experiment
  runs at a time, and new starts are blocked while the last cleanup is unverified.
- **Planned (M7):** `chaos/guards.py`, so every fault has a maximum duration, a steady-state
  check, auto-abort (for example 5xx above 50% for 2 minutes → abort and undo) and a
  verified cleanup. Every chaos run needs human approval, except benchmark runs the owner
  starts.

## Layer 6: transparency

- **Built:** `chaos_pilot/audit/log.py`. This is an append-only JSONL audit log at
  `<data dir>/audit.jsonl`. Each line records a timestamp, actor, event type (proposal,
  policy decision, approval, executed action, result, dry-run) and payload.
  - The code has no way to edit or delete entries.
  - Each line carries a hash of the line before it, so `verify()` detects any edited,
    deleted, reordered or inserted line. (This *detects* tampering. Someone with write access
    to the file could still rewrite the whole thing; shipping the log off the machine is
    future work.)
  - Secrets are redacted before anything is written.
- **Built:** dry-run. `perform(..., dry_run=True)` records exactly which AWS API call would
  be made (service, operation, parameters) and does not call it. Turn it on with
  `dry_run: true` in `chaos-pilot.yaml` or `CHAOS_PILOT_DRY_RUN=true`.
- **Tested:** `tests/test_audit_log.py` checks that the log is append-only, that tampering
  is detected, that redaction happens on disk, and that dry-run makes no call (a stubbed AWS
  client with no responses proves it).
- **Built (M6a):** the MCP server writes one `mcp_tool_call` event for every tool call:
  the tool, its arguments (redacted), the result status, whether an approval was requested
  or used, the policy verdict and any refusal reason. Executed and dry-run calls also get
  the `action_executed`/`action_result` or `action_dry_run` events from `perform()`.
  Approving or rejecting a request writes an `approval` event (who, when). **An approval
  value is never logged:** arguments are recorded with `approval_token_provided: true/false`
  in its place, and a test checks that the value appears nowhere in the log file.
  `audit://recent` shows the last 50 entries to MCP clients.
- **Not done yet (M4/M5):** the pipeline does not write to the audit log yet. Tool calls
  and LLM request summaries will be added with the agent, and approvals and executed actions
  with the v2 pipeline. The audit log page in the dashboard is also still to come.

---

## Turning v2 on

```bash
export CHAOS_PILOT_V2=true                         # default: off, v1 behaviour unchanged
cp chaos-pilot.example.yaml chaos-pilot.yaml       # optional; defaults are the safe ones
```

With the flag on, Chaos-Pilot loads and checks `chaos-pilot.yaml` and `policy/rules.yaml`
at startup, and refuses to start if either is invalid or unsafe. With it off, neither file
is read.
