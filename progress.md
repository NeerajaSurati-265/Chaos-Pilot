# Chaos-Pilot: Progress

Last updated: 2026-12-11. Sources: `decisions.txt`, `projectcontext.md`,
`docs/v2/PROJECT_CONTEXT_V2.md`, git history.
Tests: **1171 passing** on Python 3.12 (mocked AWS and LLM only; 1077 after v2 M4, 1003 before v2 M4, 805 before v2 M3, 741 before v2 M6a,
552 before v2 M2, 324 before v2 M0/M1).

## Workflow status

`inject -> detect -> AI investigator -> policy engine -> remediate / approval -> verify -> notify`

| Step | Status |
|---|---|
| Inject | Done (Bad Deployment, Config Change, task-failure experiment) |
| Detect | Done, deterministic, no AI |
| Investigator | Done: rule-based (default) and Claude-backed LLM |
| Policy engine | Done: allow-list, reversibility, blast radius, confidence, kill switch, scenario-to-action map |
| Approval | Done: human approve/reject with timeout |
| Remediation engine | Done: executors, preconditions, structured SUCCEEDED/FAILED results |
| Verify | Done: real recovery signals, not API success |
| Notify | Done: log + timeline entry once per terminal state; SNS later |
| Dashboard | C1 and C2 done (incl. analytics page, demo mode); JS syntax-checked with node but never run in a browser |

## Done and committed

- Terraform test environment (VPC, ALB, ECS, IAM, NAT) and a task-failure experiment.
- Repo hygiene, kill switch (off by default), requirements files.
- Incident lifecycle with enforced transitions and timeline, in-memory store.
- Policy engine (AUTO / HUMAN_APPROVAL / DENY).
- Pipeline, incident API, Bad Deployment scenario, test app.
- Configuration Change scenario (removes ALB-to-ECS ingress rule).
- Remediation engine, split out of the scenarios.
- Preconditions and structured FAILED results for remediation.
- Claude-backed LLM investigator (recommends only; falls back to rules on any error).
- ESCALATED terminal state for `escalate_to_human`.
- Config Change restore audit (`69e6fcd`): known-good rule captured before injection, rule
  description preserved on restore.
- Removed dead allow-list entries `restore_known_good_config` and `restore_dependency` (`69e6fcd`).

## Shared AWS client factory and Config Change revoke fix (committed: `f989e3d`, `d304173`)

- Shared boto3 client factory (`chaos_pilot/core/aws.py`): connect 5 s, read 15 s, standard
  retries, `max_attempts` 3. All 8 app clients use it.
- `ConfigChangeScenario.inject()` accepts `InvalidPermission.NotFound` on the revoke only
  after confirming the rule was present and is now gone.
- Files: core/aws.py (new), scenarios/bad_deployment.py, scenarios/config_change.py,
  experiments/task_failure.py, remediation/executors.py, tests/test_aws_client.py (new),
  tests/test_config_change.py, decisions.txt, projectcontext.md, progress.md.

## Runtime kill switch (committed: `a39d853`)

- `chaos_pilot/core/killswitch.py` (new): in-memory switch, `GET /kill-switch`,
  `POST /kill-switch/engage`, `POST /kill-switch/release`; blocks new starts with 403.
- Running incidents abort at checkpoints (before inject, after approval wait, before remediation,
  before verification, every polling iteration), run cleanup, and end in the new terminal state
  `ABORTED`. Engage sticks for the run in flight; releasing does not resume anything.
- Endpoints are unauthenticated and a restart releases the switch (local MVP only).
- Files: core/killswitch.py, tests/test_kill_switch.py (new); core/pipeline.py, core/engine.py,
  incidents/models.py, app/main.py, scenarios/bad_deployment.py, scenarios/config_change.py.

## Accurate report and verified cleanup (committed; last touched by `24d7a6f`)

- New `PENDING` initial state; an incident enters `INJECTED` only after `inject()` succeeds. A failed
  injection ends `FAILED` and never shows `INJECTED`.
- `inject()` returns `Injection(summary, injected_fault)`; scenarios expose `pre_injection_state()`.
  Both go into the report with no new AWS calls.
- Structured `cleanup` result in the report (replaces the free-text notes; a timeline entry is kept).
  New read-only `verify_cleanup()` per scenario (bounded retry, 30 s / 5 s). A failed check never
  changes the terminal state. Bad Deployment checks the revision only.
- `detect_seconds` added; `recovery_seconds` now ends at the RESOLVED entry (cleanup entries added
  after RESOLVED no longer move it).
- Files: models.py, core/pipeline.py, scenarios/base.py, bad_deployment.py, config_change.py,
  tests/test_report_accuracy.py (new); tests updated: test_pipeline.py, test_kill_switch.py,
  test_incident_lifecycle.py.
- Not implemented: refuse new starts while the last cleanup is unverified.

## Dashboard v2, part C2: analytics + demo mode (done, not yet committed)

- `GET /api/analytics` (pure functions in `app/analytics.py`) feeds the Analytics page (7 panels,
  each with a server-built one-sentence takeaway or "Not enough data yet") and now also the
  Dashboard KPIs, trend arrows and the recovery chart with its scenario filter.
- AI accuracy: ground truth is `SCENARIO_ACTIONS`; `escalate_to_human` is its own bucket, not
  correct, kept in the denominator. The page says the rule-based investigator is what is measured.
- Demo mode `CHAOS_PILOT_DEMO_DATA=true`: separate `DemoEngine` (fake scenarios/executors, real
  pipeline/policy/remediation), 13 seeded incidents run sequentially (all six outcomes), banner on
  every page and report, DEMO DATA line in md/json. No boto3 client or real scenario is created.
- Seeder releases the kill switch only if it engaged it itself.
- Shared file: `core/engine.py` got an optional `gate` argument (default unchanged).
- Tests: 290 total (+43). JS modules are checked with `node --input-type=module --check`.
- Not verified in a real browser; durations in demo mode are fake-scale.

## Dashboard v2, part C1 (committed: `1e2854b`)

- Replaced the simple UI: sidebar, KPIs, hero + scenario picker, recent incidents, scenarios band,
  incident page with flowchart / AI vs policy panels / approval card / verification / timeline,
  report card with .md, .json, print-PDF and link, `/reports/{id}` page, reports table.
- New read-only endpoints: `/api/config`, `/api/scenarios`, `/api/reports/{id}.md|.json`,
  `/reports/{id}`; `/incidents` now adds derived fields (outcome, stage_seconds, approval deadline).
- Kill switch: compact Engage (reason required) / Release (confirm) in the sidebar, existing
  endpoints only; the experiments pill is display-only.
- Approval countdown: `approval_deadline` / `approval_seconds_remaining` are computed on the
  server (timeline entry + `Pipeline.approval_timeout`); the page only counts down from them.
- Fixed: scenario labels now normalise `bad_deployment` / `bad-deployment` (v1 showed raw names).
- Chart.js 4.4.1 and Google Fonts load from CDNs (fallback fonts, "Charts are unavailable" note,
  no SRI hash). C1 computed KPIs and the recovery chart in the browser (replaced in C2).
- The commit message for `1e2854b` mentions analytics, but C1 only had a placeholder.

## Dashboard v1 notes (UI replaced by v2; these two points still apply)

- `Incident.report()` gained `explanation` (the AI panel needs it).
- Dashboard and kill-switch endpoints are unauthenticated: run uvicorn on 127.0.0.1 only, never
  `--host 0.0.0.0`.

## Pipeline gaps closed (done, not yet committed)

- NOTIFY: `chaos_pilot/notify/` (`Notifier` protocol, `LogNotifier`). Called once when an incident
  is terminal (RESOLVED, FAILED, REJECTED, ESCALATED, ABORTED), after cleanup. One log line + one
  timeline entry. A notifier error is recorded on the timeline and never changes the state. No
  SNS/email/external calls; SNS can be added as another `Notifier`.
- Escalation hand-off: ESCALATED notifications are marked `needs_human_attention` and carry the
  policy reason and the evidence. No new states.
- Cleanup gate (7a): new starts get HTTP 409 while the most recent incident's cleanup is
  unverified, until `POST /incidents/{id}/cleanup/acknowledge?reason=...`. The check runs under the
  same lock as `_running`. Dashboard banner + Acknowledge button. In memory only: a restart clears it.
- `allowed_actions` is built from the policy instance's rules (`ChaosEngine(policy=...)`).
- Config Change cleanup skips the re-add only after `RestoreSecurityGroupRule` succeeded in this
  incident (`note_remediation` hook); otherwise unchanged (re-add, tolerate Duplicate).
- The last timeline entry is now "Notification sent"; tests that read the last entry were updated.

## v2

Plan and rules: `docs/v2/PROJECT_CONTEXT_V2.md` (wins over `projectcontext.md` for v2 work).
Safety overview: `docs/v2/SECURITY.md`. v1 behaviour is unchanged while `CHAOS_PILOT_V2` is
unset or false.

| Milestone | Status |
|---|---|
| M0 Prep | Done, not yet committed |
| M1 Safety foundation | Done, not yet committed |
| M2 ShopEase workload | Done, not yet committed |
| M6a MCP shell (demo backend) | Done, committed |
| M3 Evidence tools (read-only) | Done, committed |
| M4 Investigation agent | Done, not yet committed |
| M5 Pipeline v2 + dashboard v2 + shared kill switch + approvals with no value | Done, not yet committed |
| M6b Real MCP backend | Done, not yet committed |
| M7–M11 | Not started |

### M0: Prep (done, not yet committed)

- `docs/v2/` with `PROJECT_CONTEXT_V2.md` and `SECURITY.md`.
- `CHAOS_PILOT_V2` flag, default off. When on, `ChaosEngine.v2` loads and validates the v2
  config and rules at startup and refuses to start if they are invalid. The v1 pipeline still
  uses the v1 policy either way.
- `chaos_pilot/core/config.py` loads an optional `chaos-pilot.yaml` (environments, chaos
  targets, blast radius, rules path, data dir, dry-run), with safe defaults when it is
  missing. See `chaos-pilot.example.yaml`.

### M1: Safety foundation (done, not yet committed)

| Piece | Where | Tested by |
|---|---|---|
| Policy v2 (action × env, default HUMAN_APPROVAL, 4-action allow-list, scale ≤ +2 / ≤ 6, blast radius 1 service/incident + 3 actions/hour, capped 3/10, kill switch → DENY, prod AUTO refused at load) | `chaos_pilot/policy/v2.py`, `policy/rules.yaml` | `test_policy_v2.py`, `test_policy_rules_load.py` |
| Config + flag | `chaos_pilot/core/config.py`, `core/engine.py` hook | `test_config_v2.py`, `test_v2_flag.py` |
| Audit log (append-only JSONL, hash chain, redacted payloads) + dry-run | `chaos_pilot/audit/log.py` | `test_audit_log.py` |
| Redaction (AWS keys/secrets/session tokens, bearer/API tokens, JWT, passwords, connection strings, emails, Luhn-checked cards) | `chaos_pilot/evidence/redact.py` | `test_redact.py` |
| IAM roles: ReadOnly, Remediate (tag `chaos-pilot:managed=true`), Chaos (tag `env=staging\|sandbox`), External ID trust | `deploy/customer-role/*.yaml`, `terraform/chaos_pilot_roles/` | `test_iam_templates.py`; `terraform fmt` + `validate` clean |

What's tested: every refusal path the M1 brief lists:
- a non-allow-listed action → DENY;
- scale beyond +2 or above 6 → DENY;
- prod AUTO → load error;
- kill switch engaged → DENY;
- blast radius exceeded → DENY;
- planted secrets are fully redacted, and normal log lines are left unchanged;
- the audit log is append-only and tamper-evident, and dry-run makes no call;
- with the flag unset, the v1 policy decisions are unchanged.

Not done yet:
- The v2 policy and audit log are not called by the running pipeline. That happens in M5,
  where remediation will record executed actions for the blast radius and write
  executed/result events.
- The app does not assume the IAM roles yet; it still uses local credentials.
- The chaos role lacks `ecs:RegisterTaskDefinition` and `iam:PassRole` (M7).
- No real-AWS IAM denial test yet (owner-run, later).
- Action history and the kill switch are in memory.
- Redaction is not yet applied to evidence tools or LLM requests (M3/M4).
- `terraform/chaos_pilot_roles/.terraform.lock.hcl` was generated by `terraform init` and
  still needs committing.

### M2: ShopEase workload (done, not yet committed)

Details: `shopease/README.md`, `docs/v2/M2_REPORT.md`.

| Piece | Where | Tested by |
|---|---|---|
| 5 FastAPI services + shared `common/` (env config, JSON logs, request ids, health, background log lines) | `shopease/services/`, `shopease/common/` | `tests/shopease/test_services.py`, `test_common.py`, `test_frontend.py` |
| Loadgen (Locust, steady/peak, customer-visible failure summary) | `shopease/loadgen/` | `test_loadgen.py`; 60 s live run |
| Compose + Makefile + smoke order | `shopease/docker-compose.yml`, `Makefile`, `scripts/` | `test_static.py`; live `make up` + `make smoke` |
| Terraform module per env + $5 budget | `terraform/shopease/`, `terraform/budget/`, root `shopease.tf`/`budget.tf` | `test_terraform.py`; `fmt`/`validate` clean |
| No give-away words (rule 14) | all of the above | `test_static.py` |

Not done yet:
- Terraform never planned or applied; images never pushed to ECR.
- The AWS path (ALB routing, NAT source IP rule, DynamoDB cart) is untested against AWS.
- Orders are kept in checkout-api memory.

### M5 + M6b: Pipeline v2, dashboard v2, real MCP backend (done, not yet committed)

Full suite at the end: **1171 passed, 0 failed, 0 skipped** (1077 after phase A, 1003 before
M4). Everything is tested with a scripted LLM, stubbed AWS and fake executor clients. Never
run against real AWS or the real Claude API.

| Piece | Where | Tested by |
|---|---|---|
| v2 incident (REHEARSING state, own transitions, JSON) + JSON store shared across processes | `chaos_pilot/incidents/v2.py`, `incidents/store.py` | `tests/pipeline_v2/test_pipeline_v2.py` |
| Pipeline v2 (open → investigate → plan → policy → rehearsal placeholder → approval → remediate → verify → postmortem + notify), audit per stage | `chaos_pilot/core/pipeline_v2.py` | `tests/pipeline_v2/test_pipeline_v2.py` |
| Executors ForceNewDeployment, ScaleServiceUp (stale desired count refused) | `remediation/executors.py` | `tests/pipeline_v2/test_recovery_and_executors.py` |
| Recovery checks (running == desired, targets healthy, ALB 5xx; hold + timeout), `verify:` config | `chaos_pilot/verify/recovery.py`, `core/config.py` | `test_recovery_and_executors.py`, `tests/test_config_v2.py` |
| Shared file kill switch, fail closed | `core/killswitch.py` (`FileKillSwitch`) | `tests/test_file_kill_switch.py` |
| Approvals with no value, by binding, fail closed | `mcp_server/approvals.py`, `guards.py`, `server.py`, `approve_cli.py` | `tests/test_mcp_approvals.py` |
| v2 runtime wiring, `ChaosEngine.open_incident` | `core/v2_runtime.py`, `core/engine.py` | `tests/pipeline_v2/test_dashboard_v2.py` |
| Dashboard v2 API + `/v2` views (Ask, Incident, Approvals), localhost only | `app/v2_api.py`, `app/static/v2.html`, `app/static/js/v2/` | `tests/pipeline_v2/test_dashboard_v2.py`, JS syntax test |
| Demo data for `/v2` | `chaos_pilot/demo/v2_demo.py` | `test_dashboard_v2.py` |
| Real MCP backend (`CHAOS_PILOT_MCP_BACKEND=real`) | `mcp_server/real_backend.py` | `tests/pipeline_v2/test_mcp_real_backend.py` |
| Blindness for pipeline v2, verify and the real backend | | `tests/test_blindness.py` |

Not done yet:
- **Owner checks** (in order):
  1. the dashboard with demo data;
  2. `scripts/agent_smoke.py --dry-api`, then a full run against ShopEase staging;
  3. Claude Code via MCP with the real backend;
  4. the M3 real-AWS checks.
- The blast-radius history is per process.
- Remediation uses the process's own credentials.
- No rehearsal (M8), no chaos (M7), no regression tests (M9).
- No link from the v1 dashboard to `/v2`.
- No MCP progress notifications.

### M4: Investigation agent (done, not yet committed)

Details: `docs/v2/AGENT.md`. Phase A gate: full suite **1077 passed, 0 failed, 0 skipped**
(1003 before). Not wired into a pipeline yet (M5).

| Piece | Where | Tested by |
|---|---|---|
| Tool-use loop, budgets, untrusted wrapping, LLM audit | `chaos_pilot/agent/investigator.py`, `llm.py`, `prompts.py` | `tests/agent/test_investigator.py` |
| Findings + strict submit schema, evidence-exists check | `findings.py`, `investigator.py` | `test_investigator.py` |
| Rule-based fallback (no labels) | `baseline.py` | `test_investigator.py` |
| Redaction of every LLM request, instruction-like text in evidence | `investigator.py` | `tests/agent/test_safety.py` |
| Fix planner (4 actions, grounded params, refusals) | `fix_planner.py` | `tests/agent/test_fix_planner.py` |
| Postmortem template | `postmortem.py` | `tests/agent/test_postmortem.py` |
| Agent settings in chaos-pilot.yaml (`agent.*`) | `core/config.py` | `tests/test_config_v2.py` |
| Blindness (signature, prompt, schema words) | | `tests/test_blindness.py` |
| Owner smoke script (`--dry-api`, full run) | `scripts/agent_smoke.py` | `tests/agent/test_smoke_script.py` |

Not done yet:
- Never run against the real Claude API or real AWS. Run `scripts/agent_smoke.py --dry-api`
  first.

### M3: Read-only evidence tools (done, committed)

Details: `docs/v2/EVIDENCE.md`. 12 internal tools for the M4 agent (not exposed over MCP).
198 new tests (805 → 1003 passed, 0 failed, 0 skipped).

| Piece | Where | Tested by |
|---|---|---|
| Registry, Claude tool definitions, `run_tool()` (validate, clamp, errors as data, redact **then** truncate, one `tool_call` audit event) | `chaos_pilot/evidence/registry.py` | `tests/evidence/test_registry.py`, `test_errors.py` |
| `ReadOnlyAws` allow-list (15 read ops → IAM actions) + AST check + role coverage | `client.py` | `test_readonly.py` |
| `Scope` (one env: cluster, services, region; fixed window) + config keys | `scope.py`, `core/config.py` | `test_scope.py`, `test_config_v2.py` |
| ECS tools (services, events, stopped tasks, deployments, task-definition diff) | `ecs.py` | `test_ecs.py` |
| Logs, metrics, alarm history, target health | `logs.py`, `metrics.py`, `alb.py` | `test_logs.py`, `test_metrics.py`, `test_alb.py` |
| SG rules + `check_path` (direct and via load balancer) | `network.py` | `test_network.py` |
| CloudTrail write events in scope | `cloudtrail.py` | `test_cloudtrail.py` |
| Blindness (imports, words, no tags) | `evidence/` (and `agent/` later) | `tests/test_blindness.py` |

IAM: no permission added; all calls are covered by the ReadOnly role.

Not done yet:
- Never run against real AWS. Check later: AccessDenied hints with the real role, awslogs
  groups, ALB metric dimensions, `running_tasks` (Container Insights is off), CloudTrail lag
  and matching, `check_path` on the real SGs and NAT path.
- No agent uses the tools yet (M4).

### M6a: MCP server shell with a demo backend (done, committed)

Details: `docs/v2/MCP.md`. Built ahead of M3–M5 so the MCP layer can be tried in MCP
Inspector and Claude Code now. The venv is now Python 3.12 (built with uv), because MCP SDK v2
needs 3.11 or newer.

| Piece | Where | Tested by |
|---|---|---|
| 8 tools + 3 resources, structured results, stdio `main()` (v2 flag required) | `chaos_pilot/mcp_server/server.py`, `models.py` | `test_mcp_server.py` |
| `ChaosPilotService` Protocol + scripted `DemoService` (no AWS/LLM) | `service.py`, `demo_backend.py` | `test_mcp_server.py` |
| Guards: kill switch → policy v2 / chaos targets → dry-run → approval → re-check → run | `guards.py` | `test_mcp_server.py`, `test_mcp_approvals.py` |
| Human-issued approvals (hash only, single use, 15 min, bound to the full planned call) + approve CLI | `approvals.py`, `approve_cli.py` | `test_mcp_approvals.py` |
| One audit event per tool call; approval value never logged | `server.py`, `audit/log.py` (+`MCP_TOOL_CALL`) | `test_mcp_approvals.py` |
| Blindness: no hidden-class words or forbidden imports | whole package | `test_mcp_blindness.py` |

Not done yet:
- The backend is the demo one; nothing real is read or changed. Rehearsal is `not_run`.
- The server's kill switch lives in memory in its own process; the dashboard's switch does
  not reach it (M5).
- Not yet tried by the owner in MCP Inspector or Claude Code (manual checks in `docs/v2/MCP.md`).

## Scenarios

- Bad Deployment: done
- Configuration Change: done
- Dependency Failure: proposed, not built
- Cascading Failure: proposed, not built (may be replaced by Dependency Failure)

## Next / known gaps

- Dashboard JS has never run in a browser (it is only syntax-checked with node and string-checked in tests).
- Notifications go to the log only; a real destination (SNS/email) is not built.
- LLM investigator tested with a stubbed client only; not run against the real API.
- IAM role templates exist (v2 M1) but the app does not assume them yet.

## Open questions

- Where should a real notification go (SNS topic, email)?
- Keep Cascading Failure or replace it with Dependency Failure?
