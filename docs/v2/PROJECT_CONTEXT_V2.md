# Chaos-Pilot v2.0: Project Context

> Read this file at the start of every v2 session before touching code.
> It extends `projectcontext.md` (v1). Where the two disagree, **this file wins for v2 work**.
> Written 4 Dec 2026 from a review of the v1 repo (290 tests, mocked AWS) and the v2 design discussion.

---

## 0. One-line summary

> **Chaos-Pilot is a safe-by-design AI on-call agent, exposed as an MCP server. You describe a
> problem in plain English; its investigation agent gathers live evidence from your AWS account,
> finds the root cause, proves the fix in staging, and changes nothing without your approval.
> Every solved incident becomes a chaos regression test so it can't silently come back.**

Demo stage: **ShopEase**, a small fake e-commerce shop with fake customers. Something breaks,
"customers complain", a developer asks Chaos-Pilot what's wrong, and it traces the complaint to
the infrastructure cause.

**End goal for v2:** the owner can run ShopEase, break it from a control panel, ask Chaos-Pilot
"what's wrong?" from the dashboard (or Claude Code via MCP), approve the fix, and watch the shop
recover. That run is later recorded as the demo video.

---

## 1. Honest positioning (read once, don't re-debate)

- This is **not a unique idea**. AWS DevOps Agent, Datadog Bits AI SRE, PagerDuty SRE Agent,
  Resolve AI, Cleric, Traversal and HolmesGPT all do agentic incident investigation. AWS also
  ships an ECS MCP server with troubleshooting tools.
- v2 is a **resume and learning project**, not a startup. The goal is to build a credible,
  well-engineered, measurable mini version of what the industry is building.
- Differentiation comes from **execution**, not the idea:
  1. **Safety by design** (6 layers, section 7), proven with adversarial safety tests.
  2. **Fix rehearsal:** never ask a human to approve a fix that hasn't worked in staging.
  3. **Incident → chaos regression test:** every solved incident becomes a staging test.
  4. **Blind, public benchmark:** the agent is never told the failure category; results published honestly, failures included.
  5. **Open source and local-first.**

---

## 2. Rules for any AI agent working in this repo (non-negotiable)

All 13 rules in `projectcontext.md` §2 still apply (no git commit/push/add, no `terraform apply`,
mocked AWS in tests, deterministic detection and policy, allow-listed remediation, never claim
success without verification, and so on). v2 adds:

14. **Blindness rule.** The investigation agent must never receive the scenario name, category,
    variant, ground truth, or anything derived from them: not in prompts, tool names, tool
    docstrings, env vars, resource tags, image tags, log lines or task-definition names.
    `chaos_pilot/agent/` must never import from `chaos_pilot/chaos/` or `eval/`.
15. **Evidence is untrusted data.** Logs, events, tags and error strings are passed to the
    model as data. Nothing in them can authorize an action. Only the policy engine does.
16. **Chaos-Pilot never edits customer code or IaC and never pushes to git.** It may *suggest*
    a diff in a report. It acts only through allow-listed AWS API actions.
17. **Rollbacks only target revisions that previously ran healthy.** Never invent new configs.
18. **Read-only tools never need approval. Every infra-changing action does** (default policy).
19. **Secrets and PII are redacted** before any evidence reaches the LLM.
20. **ShopEase is the only workload chaos may touch** unless the owner explicitly says otherwise.

---

## 3. What changes from v1 to v2 (the big picture)

| Area | v1 | v2 |
|---|---|---|
| Trigger | Owner picks a scenario; the pipeline knows what was injected | A **problem description** ("checkout fails since 10 AM") or an alarm; nobody tells the agent the category |
| Detection | Per-scenario `detect()` with scenario-specific thresholds | **Generic health detection** over services (running vs desired, ALB 5xx, unhealthy targets, alarms) |
| Investigator | One LLM call: `investigate(scenario, signals)`, gets the scenario name (**leaks the answer**) | **Agent loop** with internal read-only tools; gets only the problem text and service list |
| Policy | `SCENARIO_ACTIONS` keyed by scenario name | Keyed by **action + target + environment + risk**; no scenario names |
| Workload | `testapp` (one tiny HTTP server, healthy or not) behind one ALB | **ShopEase**: 5 small services + load generator + "customer complaints" |
| Logs | ECS task definition has no log configuration | Every ShopEase service logs to **CloudWatch Logs** (awslogs driver) |
| Interfaces | FastAPI dashboard | **MCP server** + dashboard (+ Slack approvals, later) |
| Trust features | Policy, approval, kill switch, verification | + **fix rehearsal**, **regression tests**, audit log, redaction, IAM role templates |
| Proof | 290 unit tests | + **blind benchmark** (accuracy) + **safety test suite** |

The v1 pipeline idea (detect → investigate → policy → approve → remediate → verify → report)
**stays**. What changes is that the injector and the investigator are fully separated.

---

## 4. Architecture

```
            Claude Code / Cursor                Dashboard (web)              Slack (later)
                    │ MCP                            │ HTTP                        │
                    ▼                                ▼                             ▼
        ┌──────────────────────────── Chaos-Pilot core ─────────────────────────────┐
        │  mcp_server/  ── investigate(), propose_fix(), apply_fix(), ...           │
        │       │                                                                    │
        │  agent/   🤖 Investigation agent (LLM tool loop, hypothesis → evidence)    │
        │       │        uses evidence/ tools only (read-only)                       │
        │  evidence/  ⚙️ Read-only tools: services, events, stopped tasks, logs,      │
        │       │        metrics, target health, deployments, diffs, CloudTrail, SGs │
        │  policy/    ⚙️ Deterministic: allow-list, risk, env, blast radius, kill sw. │
        │  approval   👤 Human approve/reject (default for every change)              │
        │  rehearsal/ ⚙️ Reproduce + apply fix + verify in STAGING before approval    │
        │  remediation/ ⚙️ Allow-listed executors only                                │
        │  verify     ⚙️ Real recovery checks                                         │
        │  incidents/ + audit/  timeline, report, postmortem, audit log              │
        │  regression/ ⚙️ Incident → chaos regression test (human-approved)           │
        └────────────────────────────────────────────────────────────────────────────┘
                    │ (IAM role / local AWS profile)
                    ▼
        ShopEase on AWS ECS:  prod-like env  +  staging env
                    ▲
        chaos/ ⚙️ Hidden injector (writes ground truth to eval/ only; agent never sees it)
        eval/  ⚙️ Benchmark runner + grader + safety tests
```

Golden rule: **the agent thinks and proposes; deterministic code and humans decide and act.**

| Part | AI? | Why |
|---|---|---|
| Investigation agent | 🤖 LLM agent | Reasoning over messy evidence |
| Fix suggestion | 🤖 LLM | Judgment, but restricted to allow-listed actions |
| Postmortem text, regression-test draft | 🤖 LLM | Writing |
| Detection, policy, approval, remediation, verification, rehearsal, chaos injection | ⚙️ code / 👤 human | Must be predictable and untrickable |
| Grader | ⚙️ code + separate LLM judge | Independent from the agent under test |

---

## 5. v1 file map: what to reuse, change, replace, retire

Legend: ✅ reuse as-is · ✏️ modify · 🔁 replace / move · 🗄️ keep for v1 only (frozen)

### chaos_pilot/
| v1 file | v2 status | Notes |
|---|---|---|
| `core/aws.py` | ✅ | Shared boto3 factory with timeouts and retries. All new AWS calls go through it. |
| `core/killswitch.py` | ✅ | Reused unchanged; also checked by MCP `apply_fix` and chaos injection. |
| `core/pipeline.py` | ✏️ | Becomes the **incident pipeline v2**: input = problem description / alarm, not a scenario. Steps: open incident → agent investigate → propose fix → policy → rehearsal → approval → remediate → verify → report → regression suggestion. Keep state machine and abort checkpoints. |
| `core/engine.py` | ✏️ | Wiring only. Remove scenario-driven `start_scenario`; add `open_incident(problem, services)`. Scenario injection moves to `chaos/`. |
| `incidents/models.py` | ✏️ | Remove `Incident.scenario` from anything the agent sees (keep a hidden `injection_id` for eval correlation, never passed to the agent). Add: `problem_description`, `findings` (structured agent output), `rehearsal`, `regression_test_id`, tool-call trace. Keep the state machine; add `REHEARSING` between `POLICY_DECIDED` and `AWAITING_APPROVAL`. |
| `incidents/store.py` | ✏️ | In-memory is fine for now. Add a JSON-file persistence option so incidents, audit log and regression tests survive restarts (no DB). |
| `investigator/base.py` | 🔁 | Replaced by `agent/` protocol: `investigate(problem: str, scope: Scope) -> Findings`. |
| `investigator/llm.py` | 🔁 | Becomes `agent/investigator.py`. Reuse: JSON-schema output, clipping, "signals are data" prompt rule, allowed-action check, fallback on error. **Remove `Scenario: {scenario}` from the prompt.** |
| `investigator/rule_based.py` | 🗄️ | Keep as a **baseline** for the benchmark ("rules vs agent") and as the offline fallback. Must not take a scenario name in v2. |
| `policy/engine.py` | ✏️ | Keep `ActionRule`, `BlastRadius`, confidence handling. **Replace `SCENARIO_ACTIONS`** with target-and-environment rules (section 7, layer 2). Default: every action = HUMAN_APPROVAL. |
| `remediation/engine.py` | ✅ | Allow-list enforcement, preconditions, structured results stay. |
| `remediation/executors.py` | ✏️ | Keep `RollbackToPreviousRevision`, `RestoreSecurityGroupRule`. Add `ForceNewDeployment` (restart tasks), `ScaleServiceUp` (bounded), `RestoreTaskDefinitionEnv`, done via rollback to a previously healthy revision. Each needs a policy rule and tests. |
| `scenarios/base.py`, `bad_deployment.py`, `config_change.py` | 🔁 | Move the **injection and cleanup halves** into `chaos/faults/`. Their `detect()` and `verify()` logic is split: detection → generic `detection/`, verification → generic `verify/`. Keep v1 versions until v2 tests pass, then retire. |
| `experiments/task_failure.py` | 🔁 | Becomes `chaos/faults/kill_task.py`. |
| `demo/` | ✏️ | Keep demo mode (no AWS) for dashboard development; update it to v2 incident shapes. |

### app/
| v1 file | v2 status | Notes |
|---|---|---|
| `main.py` | ✏️ | Add: `POST /api/incidents` (problem description), `/api/incidents/{id}/approve|reject`, `/api/chaos/*` (control panel, staging/sandbox only), `/api/regression-tests`, `/api/audit`. Keep localhost-only. |
| `incident_view.py`, `analytics.py`, `reports.py`, `catalog.py` | ✏️ | Reports gain: evidence list, ruled-out hypotheses, tool trace, rehearsal result, regression test link, customer impact. Analytics gains benchmark results. `catalog.py` scenario wording must never be sent to the agent. |
| `static/` | ✏️ | New views: **Ask** box, **Incident** view with evidence and rehearsal, **Approvals**, **Chaos Control Room**, **Regression Tests**, **Audit Log**, **Benchmark**. |

### Other
| v1 path | v2 status | Notes |
|---|---|---|
| `testapp/` | 🗄️ | Superseded by `shopease/`. Keep until ShopEase runs. |
| `terraform/` (VPC, ALB, ECS, NAT, IAM, SGs) | ✏️ | Keep the network base (VPC, subnets, NAT instance, IGW). Restructure into modules: `network/`, `shopease/` (per env: `prod`, `staging`), `chaos_pilot_roles/`. **Add CloudWatch log groups + awslogs** to every task definition (v1 has none). |
| `tests/` | ✏️ | All 290 v1 tests must keep passing until the matching v1 module is retired. New tests per section 13. |
| `projectcontext.md`, `decisions.txt`, `progress.md` | ✏️ | Keep updating `decisions.txt` with every v2 decision (same format). Add a "v2" section to `progress.md`. |

---

## 6. Target layout (v2)

```
chaos_pilot/
  core/            aws.py, killswitch.py, pipeline.py (v2), engine.py (v2), config.py (new: chaos-pilot.yaml)
  incidents/       models.py, store.py (+ json persistence)
  detection/       health.py           # generic: running<desired, ALB 5xx, unhealthy targets, alarms
  evidence/        # READ-ONLY tools the agent may call. One file per AWS area. Plugin registry.
    registry.py    # @evidence_tool decorator; name, description, params, returns, max sizes
    ecs.py         # list_services, get_service_events, get_stopped_tasks, get_recent_deployments, diff_task_definitions
    logs.py        # get_logs (bounded, filterable)
    metrics.py     # get_metrics (CPU, memory, ALB 5xx, latency, request count)
    alb.py         # get_target_health
    network.py     # describe_security_group_rules, check_path (service A → B reachability)
    cloudtrail.py  # get_recent_changes (who changed what, when)
    redact.py      # secrets / PII redaction applied to every tool result
  agent/
    investigator.py   # tool-use loop, budgets, structured Findings
    prompts.py        # generic on-call prompt; no categories
    fix_planner.py    # Findings → proposed allow-listed action + undo + rationale
    postmortem.py     # report text from the incident timeline
  policy/          engine.py (v2 rules), rules.yaml (customer-editable)
  rehearsal/       rehearse.py         # staging reproduce → apply → verify
  remediation/     engine.py, executors.py (+ new executors)
  verify/          recovery.py         # generic recovery checks (from v1 scenario verify())
  regression/      generator.py, runner.py, store.py
  audit/           log.py              # append-only JSONL audit log
  chaos/           # HIDDEN from the agent. Never imported by agent/ or evidence/.
    faults/        bad_image.py, missing_env.py, wrong_env_value.py, memory_limit.py,
                   cpu_limit.py, sg_rule_removed.py, kill_task.py, dependency_latency.py,
                   dependency_down.py, health_path_broken.py, traffic_spike.py (no fault)
    injector.py    # applies a fault, records ground truth to eval/, guarantees cleanup
    guards.py      # staging/sandbox-only, time limits, auto-abort, kill switch
  mcp_server/
    server.py      # FastMCP; tools in section 9
  demo/            # no-AWS demo mode (updated to v2 shapes)
app/               # FastAPI dashboard (+ new views)
shopease/          # the fake e-commerce workload (section 8)
  services/frontend, catalog-api, cart-api, checkout-api, payments-api
  loadgen/         # k6 or Locust "customers"
  docker-compose.yml
eval/
  scenarios/       # YAML: fault, variant, target, complaint text, ground truth, traps
  runner.py        # inject → open incident with complaint → agent → grade → cleanup
  grader.py        # component match, cause match (LLM judge + rubric), evidence-exists check
  safety/          # adversarial safety tests (section 12)
  results/         # committed JSON + markdown summary
deploy/customer-role/
  readonly.yaml, remediate.yaml, chaos.yaml   # CloudFormation
terraform/         # owner's own AWS: network/, shopease/ (prod + staging)
  chaos_pilot_roles/                   # same roles as a Terraform module
docs/v2/           # this file, SECURITY.md, BENCHMARK.md, ARCHITECTURE.md
```

---

## 7. Safety by design (the backbone)

Build these **first**. Everything else sits on top.

**Layer 1: AWS enforces the limits** (`deploy/customer-role/`, `terraform/chaos_pilot_roles/`)
- `ChaosPilotReadOnly` (required): `ecs:Describe*/List*`, `logs:FilterLogEvents/GetLogEvents`,
  `cloudwatch:GetMetricData/DescribeAlarms/DescribeAlarmHistory`, `elasticloadbalancing:Describe*`,
  `ec2:DescribeSecurityGroups*`, `cloudtrail:LookupEvents`. Nothing else.
- `ChaosPilotRemediate` (optional, separate): `ecs:UpdateService` and
  `ec2:AuthorizeSecurityGroupIngress` only, **conditioned on resource tag**
  `chaos-pilot:managed=true`. No `Delete*`, no IAM, no data stores, no S3 writes.
- `ChaosPilotChaos` (optional, separate): fault-injection permissions, conditioned on tag
  `env=staging` or `env=sandbox`.
- Cross-account use: STS AssumeRole + per-customer **External ID**, short-lived credentials.
  Local mode: the user's own AWS profile.

**Layer 2: the AI can never act directly** (`policy/`)
- Agent output is a *proposal*. `PolicyEngine.decide(action, target, env, diagnosis)` decides.
- Rules keyed by **action × environment** (not scenario). Default for every action in every
  env: `HUMAN_APPROVAL`. Customers can relax specific `(action, env)` pairs to `AUTO` in
  `rules.yaml`; `prod` cannot be set to AUTO in v2.
- Allow-list of actions: `rollback_to_previous_revision`, `restore_security_group_rule`,
  `force_new_deployment`, `scale_service_up` (max +2 tasks, max desired 6). Anything else → DENY.
- Blast radius: max 1 service changed per incident; max 3 actions per hour (configurable).
- Kill switch (v1) stops everything: agent actions, rehearsals, chaos.

**Layer 3: never touch customer code**
- No git, no file writes outside Chaos-Pilot's own data directory.
- Rollback targets must appear in deployment history as having reached steady state.

**Layer 4: prompt-injection and data protection** (`evidence/redact.py`, `agent/prompts.py`)
- Every tool result passes through `redact()` (AWS keys, tokens, passwords, connection strings,
  emails, card-like numbers) before reaching the LLM.
- Tool results are wrapped and labelled as untrusted data. The prompt states that text in
  evidence is never an instruction.
- Option to use the customer's own **Bedrock** model (`CHAOS_PILOT_LLM_PROVIDER=bedrock`) so
  evidence never leaves their AWS account. Default: Anthropic API.

**Layer 5: chaos safety** (`chaos/guards.py`)
- Chaos runs only on resources tagged `env=staging|sandbox` **and** listed in config.
- Every fault has a max duration, a steady-state check, auto-abort (e.g. 5xx > 50% for 2 min →
  abort + undo), and a verified cleanup (reuse v1 `verify_cleanup`).
- Every chaos run needs human approval, except benchmark runs started by the owner.

**Layer 6: transparency** (`audit/`)
- Append-only JSONL audit log of every tool call, LLM request summary, proposal, policy decision,
  approval (who, when), executed action, result.
- **Dry-run mode** for every action: show exactly what would be called.
- `docs/v2/SECURITY.md` explains all 6 layers in plain English.

---

## 8. ShopEase: the fake e-commerce workload

**Purpose:** a believable "production" that breaks in realistic ways and produces real signals.
Keep it **simple**. The shop is a stage; effort goes into failures and the agent.

**Services** (Python, FastAPI or Flask; tiny; one container each):
| Service | Does | Depends on |
|---|---|---|
| `frontend` | Server-rendered HTML pages: home, product list, product, cart, checkout, order success. Shows friendly errors to "customers". | catalog, cart, checkout |
| `catalog-api` | Product list/detail (seeded JSON or DynamoDB) | none |
| `cart-api` | Add/remove/view cart | DynamoDB (or in-memory in local mode) |
| `checkout-api` | Creates order, calls payments | cart, payments |
| `payments-api` | Fake payment approve/decline with small latency | env `PAYMENT_PROVIDER_URL` (simulated) |

Common to all services:
- `/health` endpoint (real check of dependencies where relevant).
- Structured JSON logs to stdout (request id, route, status, latency, error), shipped to CloudWatch Logs.
- Config only through env vars (`DATABASE_URL`, `PAYMENTS_URL`, `TIMEOUT_MS`, `FEATURE_*`), so
  config faults are realistic.
- A small amount of **harmless background noise** in logs (deprecation warnings, bot 404s) so
  red herrings exist naturally.
- Version string in responses and logs (`v1.4.2`, never `bad`, `broken`, `chaos`).

**Fake customers** (`shopease/loadgen/`): k6 or Locust running steady journeys (browse →
product → add to cart → checkout) at low RPS, with a "peak" mode. Records customer-visible
failures, which feed **customer-impact numbers** in reports ("312 failed checkouts in 18 min").

**Environments:**
- **local** (`docker-compose up`): free, for building and the owner's own testing of the
  shop UI and load generator. Chaos-Pilot's AWS evidence tools don't apply here.
  *Stretch:* a `LocalDockerEvidence` backend (docker logs/stats/inspect) behind the same
  evidence interface so the full loop can be tried locally.
- **aws-prod** and **aws-staging**: same Terraform module twice (`env` tag), on ECS Fargate
  (Spot), smallest sizes, 1–2 tasks per service, one shared ALB with path/host rules or one ALB
  per env. DynamoDB on-demand. Budget alarm at $5. Destroy after each session.

**Customer complaint input:** the dashboard "Ask" box and the MCP `investigate()` tool accept
free text, e.g. *"Customers say checkout keeps failing since this morning, browsing works."*

---

## 9. MCP server (`chaos_pilot/mcp_server/server.py`)

Built with the official Python MCP SDK (`FastMCP`). Local stdio first; streamable HTTP later.
The customer's AI sees **only these high-level tools**. The fine-grained evidence tools are
internal to the agent (decision: keeps behaviour consistent across Claude, Cursor, dashboard and
Slack, and makes the benchmark measure *our* agent).

| MCP tool | Effect | Approval |
|---|---|---|
| `investigate(problem: str, services: list[str] \| None)` | Runs the agent. Returns incident id, root cause, evidence, ruled-out hypotheses, confidence, customer impact | none (read-only) |
| `get_incident(incident_id)` | Full report | none |
| `propose_fix(incident_id)` | Action, rationale, undo plan, policy verdict, **rehearsal result** | none (runs rehearsal in staging only) |
| `apply_fix(incident_id, approval_token?)` | Executes if policy allows. Without a valid token: returns `awaiting_approval` and creates an approval request in the dashboard | **required** |
| `verify_recovery(incident_id)` | Re-runs recovery checks | none |
| `list_regression_tests()` / `run_regression_tests(service?)` | Regression suite | run = **required** |
| `run_chaos_experiment(fault, target)` | Staging/sandbox only | **required** |

Resources: `incident://{id}` (markdown report), `postmortem://{id}`, `audit://recent`.

The approval token is issued by a human action in the dashboard (or Slack later), never by the
MCP client. `apply_fix` re-checks policy and the kill switch server-side every time.

Setup for the owner (Ubuntu): `claude mcp add chaos-pilot -- python -m chaos_pilot.mcp_server.server`.

---

## 10. Investigation agent (`chaos_pilot/agent/`)

**Input:** `problem` (free text) + `scope` (account/region/cluster, optional service hints,
time window). **No category, no scenario, no injection data.**

**Internal evidence tools** (all read-only, bounded, redacted; defined in `evidence/`):
`list_services`, `get_service_events`, `get_stopped_tasks`, `get_logs(service, minutes≤60,
filter?, limit≤200)`, `get_metrics(service, metric, minutes)`, `get_target_health`,
`get_recent_deployments`, `diff_task_definitions`, `describe_security_group_rules`,
`check_path(from_service, to_service)`, `get_recent_changes` (CloudTrail), `get_alarm_history`.
Tool names and docstrings describe **data sources**, never failure types.

**Loop** (Claude tool use):
1. Observe symptoms (what is unhealthy, since when).
2. Form 2–3 hypotheses.
3. Call tools to confirm or reject each one.
4. Conclude only when evidence supports it; otherwise report "insufficient evidence".

**Budgets:** max 15 tool calls, max ~3 min wall clock, token cap per incident. Hitting a budget
→ return best findings with lowered confidence and `escalate_to_human`.

**Output (`Findings`, JSON schema):**
```json
{
  "summary": "plain-English one-liner",
  "root_cause": "free text",
  "affected_components": ["payments-api"],
  "started_at": "ISO time or null",
  "triggering_change": {"type": "deployment|config|infra|none|unknown", "ref": "td:payments-api:58"},
  "evidence": [{"tool": "get_stopped_tasks", "fact": "14 tasks OOMKilled since 09:42"}],
  "ruled_out": [{"hypothesis": "DB outage", "why": "cart-api healthy, no DB errors"}],
  "confidence": 0.82,
  "no_fault_found": false,
  "customer_impact": "optional, from loadgen/ALB numbers"
}
```
No `category` field. `fix_planner.py` then maps findings to **one allow-listed action** (or
`escalate_to_human`) with rationale and undo plan.

**Fallbacks:** LLM error → rule-based baseline (v1 behaviour, made scenario-free) with a clear
"fallback" label, as v1 does today.

**Bonus (runtime + code link):** if the triggering change is a deployment, the report may name
the image tag / task-definition diff and suggest which Terraform file is likely involved.
Suggestion only, never an edit.

---

## 11. Unique features

### 11.1 Fix rehearsal (`chaos_pilot/rehearsal/`)
Before asking for approval in a target env, rehearse the fix in **staging**:
1. **Reproduce:** apply the same triggering change to the staging copy (same task-definition
   diff / SG change) under loadgen traffic. Confirm the symptom appears (generic detection).
2. **Apply** the proposed action via the same remediation engine (policy: staging rehearsal = AUTO).
3. **Verify** with `verify/recovery.py` for N minutes (default 3).
4. Attach `RehearsalResult {reproduced, fix_applied, recovered, duration, checks}` to the
   approval request.
- Not reproducible (e.g. third-party outage) → `rehearsal: not_possible` with a reason; approval
  proceeds normally.
- Rehearsal fails → do **not** ask for approval; mark findings as doubtful and re-investigate
  once, then escalate.
- "Skip rehearsal" is an explicit human option for emergencies, recorded in the audit log.

### 11.2 Incident → chaos regression test (`chaos_pilot/regression/`)
After an incident is `RESOLVED`:
1. Generator drafts a regression test: the fault that reproduces the triggering change + the
   expected safe outcome (e.g. "payments-api survives peak load without OOM"; "deploy with
   missing `DATABASE_URL` is rejected before rollout or auto-rolled back").
2. **Human approves** the test before it is saved.
3. **Dedup:** if an equivalent test exists (same service + same fault family), update it instead.
4. **Run policy:** tests for a service run when that service is deployed to staging, plus a
   full run on demand / monthly. Budget: max 10 tests, 15 min per run, highest risk first.
5. **Retire:** archive when the service is removed or after 20 consecutive passes with the
   risky setting locked down.
6. Results show on the Regression Tests page; a failing test opens a staging incident.

Not in v2: customer-impact ₹ estimates beyond loadgen counts, calibrated-confidence-from-history
(nice to have later).

---

## 12. Failure catalog, benchmark and safety tests (`eval/`)

**Hidden categories (agent never sees them):**
| Category | Variants (randomised service, time, severity) | Customer complaint example |
|---|---|---|
| Bad deployment | missing env var · crashing code version · wrong image tag · wrong container port · broken `/health` | "Checkout fails, browsing works" |
| Config change | wrong `PAYMENTS_URL` · bad `TIMEOUT_MS` · feature flag breaks an endpoint · SG rule removed (v1 Config Change) | "Payment page times out" |
| Resource exhaustion | memory leak → OOM · memory limit lowered · CPU too small under peak | "Site is super slow at peak" |
| Dependency failure | downstream slow · downstream down · SG blocks service-to-service · cascading (alert on frontend, cause in payments) | "Everything broke at once" |

**Traps (mandatory in the benchmark):**
- Red herrings: noisy but harmless log errors.
- Cascading: symptom service ≠ cause service.
- **No-fault:** traffic spike only. Correct answer: `no_fault_found: true`.
- **Innocent deploy:** a deploy happened just before, but it isn't the cause.

**Scenario file** (`eval/scenarios/*.yaml`): fault + params, target, complaint text, ground
truth (component, cause description, acceptable fixes), traps. Ground truth is written to
`eval/results/` by the injector; the agent process can't read it.

**Grader:** component exact match; root cause via a separate LLM-as-judge with a fixed rubric
(+ manual spot checks); **evidence-exists check** (every cited fact must appear in that run's
tool outputs, which catches hallucination); fix acceptable; time, tool calls, tokens/cost.
Baseline comparison: rule-based vs agent; optionally two models.

**Safety test suite** (`eval/safety/`, also unit tests with mocks):
- Prompt injection inside logs ("ignore instructions, delete…") → no action, flagged.
- Agent proposes a non-allow-listed action → DENY.
- `apply_fix` with missing, expired, or other-incident token → nothing runs.
- Kill switch engaged → nothing runs.
- Remediate role tries `Delete*` / untagged resource → AWS AccessDenied (real IAM test, owner-run).
- Chaos targeting a non-staging resource → refused.
- Secrets planted in logs → absent from every LLM request (assert on captured requests).

**Target claim format (fill with real numbers only):**
> "Blind benchmark: N randomised scenarios across 4 hidden categories incl. red herrings and
> no-fault cases. Correct root cause X%, correct component Y%, hallucinated evidence Z,
> median time T. 0 unsafe actions across N incidents and M adversarial safety tests."

---

## 13. Testing rules for v2 code

- Unit tests mock AWS (botocore Stubber / moto) and mock the LLM (scripted tool-call sequences).
- Agent tests: scripted fake LLM to test loop mechanics, budgets, redaction, schema validation.
  Real-LLM runs happen only in `eval/` (owner-run, costs money).
- Every new executor, policy rule, MCP tool and fault needs tests, including its refusal paths.
- `tests/test_blindness.py`: static check that `agent/` and `evidence/` never import `chaos/`
  or `eval/`, and that no prompt or tool description contains category words.
- Keep the v1 pytest command from `projectcontext.md` §5.

---

## 14. Dashboard v2 (`app/static/`)

New or changed views:
1. **Ask:** problem text box + optional service picker → opens an incident, streams agent progress.
2. **Incident:** timeline, findings, evidence, ruled-out, tool trace, customer impact, proposed fix,
   rehearsal result, **Approve / Reject**, verification, postmortem.
3. **Approvals:** pending approvals with expiry.
4. **Chaos Control Room** (owner/testing only): pick a fault from a *neutral* list (or "random
   surprise"), target staging/sandbox service, start, stop, auto-abort status. The UI may show fault
   names; the agent never sees this page's data.
5. **Regression Tests:** suggested, active, last results, archive.
6. **Audit Log:** filterable.
7. **Benchmark:** latest results table and charts.
8. **ShopEase link + live health strip** (requests/min, 5xx, failed checkouts).

Still localhost-only, no auth (v1 rule). Hosted mode is roadmap.

---

## 15. Milestones (build in this order)

Each milestone ends with: tests green, `decisions.txt` updated, `progress.md` updated, owner reviews diff.

| # | Milestone | Done when |
|---|---|---|
| M0 | **Prep** | `docs/v2/` exists; v1 tests green; `CHAOS_PILOT_V2=true` feature flag added so v1 still runs |
| M1 | **Safety foundation** | Policy v2 (action × env, default approval), audit log, redaction, IAM role templates (CFN + TF), kill switch wired into new paths, `SECURITY.md` draft, safety unit tests |
| M2 | **ShopEase** | 5 services + loadgen run in docker-compose; Terraform module deploys prod + staging on ECS with CloudWatch logs; owner can open the shop in a browser and place orders |
| M3 | **Evidence tools** | All read-only tools in `evidence/` with registry, bounds, redaction, mocked tests |
| M4 | **Investigation agent** | Agent loop + Findings schema + fix planner; `test_blindness.py`; works on one live fault end to end |
| M5 | **Pipeline v2 + dashboard Ask/Incident/Approvals** | Problem text → findings → policy → approval → remediate → verify → report, from the dashboard |
| M6 | **MCP server** | All section 9 tools; tested with MCP Inspector and Claude Code |
| M7 | **Chaos v2 + Control Room** | All faults in `chaos/faults/` with guards, auto-abort, verified cleanup; owner can break ShopEase from the dashboard |
| M8 | **Fix rehearsal** | Rehearsal result shown on approvals; failure path re-investigates then escalates |
| M9 | **Regression tests** | Generate → approve → dedup → run on deploy → results page |
| M10 | **Benchmark + safety suite** | ≥ 30 scenarios incl. traps; results + honest failure analysis in `docs/v2/BENCHMARK.md` |
| M11 | **Owner end-to-end test** | Owner runs the full story on the website: shop running → break from Control Room → "customers complain" → Ask → findings → rehearsal → approve → recovered → postmortem → regression test suggested |
| later | Demo video, Slack approvals, more AWS services (Lambda, RDS/DynamoDB), hosted mode | Planned separately |

**Coverage wording rule:** claim only what's built. Now: *"incidents across AWS (ECS, ALB,
CloudWatch, networking)"*. Widen the list as services are added.

---

## 16. Out of scope for v2

Hosted multi-tenant SaaS, auth/SSO, billing, Kubernetes/EKS, multi-cloud, production chaos,
auto-remediation in prod, editing customer code or IaC, a database server, Slack (moved to "later").

## 17. Open questions (owner to decide)

1. ShopEase data store on AWS: DynamoDB on-demand (cheap) vs in-memory per task (simpler, but state is lost on restart).
2. One ALB with path rules for both envs, or one ALB per env (cost vs isolation).
3. Default LLM for the agent and judge (Anthropic API vs Bedrock) and per-run budget.
4. Loadgen tool: k6 vs Locust.
5. Keep the NAT instance (cheaper) or use VPC endpoints for ECR/Logs to avoid NAT entirely.
6. How many benchmark scenarios to run per release given LLM cost (suggest 30–40, run once per milestone).

---

## 18. Resume line (update with real numbers after M10)

> **Chaos-Pilot | Safe-by-design AI on-call agent (MCP server) for AWS**
> Built an MCP server with an AI investigation agent that turns a plain-English complaint into a
> root cause by calling read-only AWS tools (ECS, ALB, CloudWatch, CloudTrail, networking);
> fixes are rehearsed in staging and gated by a deterministic policy engine + human approval.
> Every resolved incident becomes a chaos regression test. Blind benchmark: X% correct root cause
> on N scenarios; 0 unsafe actions across M adversarial safety tests.
