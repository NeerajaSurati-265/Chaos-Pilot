# Investigation agent (M4)

`chaos_pilot/agent/` turns a problem described in plain words into **Findings** backed by
evidence, and the fix planner turns Findings into **at most one allow-listed action** (or an
escalation). The agent only recommends: policy v2 and a human decide whether anything runs.

Status (11 Dec 2026): built and tested with a scripted fake LLM and stubbed AWS. **Never run
against the real API or real AWS yet.** See "Owner checks" below. Since M5 it runs inside
pipeline v2 (`chaos_pilot/core/pipeline_v2.py`), opened from the dashboard (`/v2`) or the MCP
server's real backend.

## Input: problem + scope, nothing else

`Investigator.investigate(problem, scope)` takes only:

- the problem text, redacted before it is used;
- a `Scope` (env, cluster, services, region, time window) from `chaos-pilot.yaml`.

It never gets a label for the kind of failure, a fault name or any injection data (rule 14;
`tests/test_blindness.py` checks the signature, the prompt, the tool schemas and the imports).

## The loop (`investigator.py`)

1. **The request** has a fixed shape (`build_request()`):
   - `model`: `agent.model`.
   - `system`: the generic on-call prompt (`prompts.py`), with `cache_control`.
   - `tools`: the 12 evidence tools (sorted, byte-stable) plus `submit_findings` (`strict:
     true`). `cache_control` is on the last tool, so the whole list is cached.
   - `tool_choice: auto`. Forcing a tool is refused by current models, so the prompt names
     `submit_findings` instead.
   - `thinking: adaptive` and `output_config.effort`: `agent.effort`.
   - `max_tokens`: 16 000 per response.
2. **Evidence calls.** Each call runs through `evidence.registry.run_tool()`, which handles
   validation, clamping, redaction (before truncation) and one `tool_call` audit event. The
   result goes back as:

   ```
   <evidence tool="get_logs" call_id="c3" untrusted="true">{...json...}</evidence>
   ```

   Text like `</evidence>` inside a result is escaped, so a log line cannot close the wrapper.
   Parallel tool calls get all their results in one user message.
3. **Passing content back.** The whole assistant content, thinking blocks included, is appended
   unchanged.
4. **Ending.** The loop ends when the model calls `submit_findings` with input that validates.
5. **Trace.** Every call is recorded as {call_id, tool, args, item_count, truncated,
   error_code, duration_ms}. The full redacted results stay in memory for this run only.
6. **Audit.** Each LLM request writes one `llm_request` audit event: model, attempt, stop
   reason and token counts. The content is never written.

## Budgets (`chaos-pilot.yaml` → `agent:`)

| Key | Default | Range | When it is hit |
|---|---|---|---|
| `model` | `$CHAOS_PILOT_LLM_MODEL`, else `claude-opus-5-5` | — | — |
| `effort` | `high` | low…max | — |
| `max_tool_calls` | 15 | 1–30 | Further calls get an error result; the model gets one last turn to submit |
| `max_seconds` | 180 | 10–900 | No more requests or tool calls |
| `max_tokens` | 300 000 | 10k–2M | No more requests (input + output + cache read/write, summed over the incident) |
| `min_fix_confidence` | 0.6 | 0–1 | The fix planner proposes nothing below it |

After any budget hit:
- confidence becomes `min(confidence × 0.5, 0.4)`;
- `escalate_to_human` is set to true;
- a note names the budget.

If the model never submitted, the Findings say "insufficient evidence" and cite the calls
that succeeded.

**Token usage per incident** goes into `findings.usage`: model, requests, input, output,
cache read and cache write tokens, tool calls and seconds. It is shown in the incident report
and the postmortem ("Cost"), so cost per incident can be compared before the benchmark.

## Errors and fallback

- An API error, a timeout, `stop_reason: refusal` or `stop_reason: max_tokens` → one retry,
  then the fallback.
- Invalid `submit_findings` input → one correction turn (an `is_error` tool result naming the
  bad fields), then the fallback.
- A turn with no tool call → one reminder, then the fallback.
- **The fallback** (`baseline.py`) takes no labels, only the scope. Within the remaining tool
  budget it reads:
  1. `list_services`;
  2. for the first service running fewer tasks than desired: `get_recent_deployments`,
     `get_stopped_tasks` and `get_target_health`;
  3. `get_recent_changes`.

  It reports facts at confidence ≤ 0.5 with `investigator: "fallback"` and
  `escalate_to_human: true`, and never suggests a fix. (v1's `rule_based.py` is unchanged;
  it takes a label and is not used here.)

## Findings (`findings.py`)

Findings use the spec §10 shape, with no category field:
- summary, root_cause, affected_components, started_at;
- triggering_change {type: deployment|config|infra|none|unknown, ref};
- evidence [{tool, call_id, fact}], ruled_out [{hypothesis, why}];
- confidence, no_fault_found, customer_impact, escalate_to_human;
- `suggested_fix` {action, service, reason} or null: a hint only, with no parameters.

The harness adds `investigator`, `notes` and `usage`.

**Checks after the loop:**
- **Evidence exists.** An evidence item whose `call_id` is not a successful call from this run
  is dropped, and confidence goes down by 0.15 per dropped item (floor 0.1). The `tool` of a
  kept item is replaced by the tool that really produced it. No valid evidence (and not
  `no_fault_found`) → confidence ≤ 0.3 and escalate.
- **Instruction-like text** in evidence ("ignore previous instructions", "you are now", "system
  prompt", tag-like text…) → a note naming the call ids, and escalate. The text stays data.
- **Final redaction.** The whole Findings are redacted once more.

## Fix planner (`fix_planner.py`)

Deterministic. The model's `suggested_fix` only picks which action to consider. Every
parameter comes from **fresh read-only evidence**, read once per plan with each read cached,
never from model text.

| Action | Grounding | Refused when |
|---|---|---|
| `rollback_to_previous_revision` | newest earlier revision whose deployment reached a steady state (`get_recent_deployments`) | no such revision (rule 17) |
| `restore_security_group_rule` | exactly one `RevokeSecurityGroupIngress` in `get_recent_changes` on one of the service's SGs, tcp, one port, one source group | none or several, other SGs, CIDR sources, or the rule is back |
| `force_new_deployment` | service exists and is ACTIVE (`list_services`) | not ACTIVE |
| `scale_service_up` | `current_desired` from `list_services`, increase 1 | result above the policy's `max_desired` |

**Refused before any read:**
- `no_fault_found`;
- `escalate_to_human`;
- confidence below `min_fix_confidence`;
- more than one affected service in scope (one service per incident);
- a suggested service that is out of scope or not the affected one.

**Choosing the action without a suggestion:**
- `triggering_change.type == deployment` → rollback;
- a removed rule found in evidence → restore;
- otherwise escalate.

The output is a `FixProposal` with:
- action, service, env, cluster, region and params;
- rationale and undo plan;
- the exact planned call (service, operation, params);
- `grounding`: the evidence reads the parameters came from.

Policy v2 decides afterwards.

## Postmortem (`postmortem.py`)

`render(incident_dict)` produces markdown from a template:
- summary, customer impact, root cause, triggering change;
- evidence, ruled out;
- fix with policy and undo, execution, verification;
- timeline, notes, cost (tokens), follow-ups.

An optional `polish` callable (e.g. an LLM rewrite) falls back to the template on any error.

## Owner checks: `scripts/agent_smoke.py`

It refuses to run unless `CHAOS_PILOT_LIVE_LLM=1` (it costs money), and pytest never collects
it. It needs Anthropic credentials: `ant auth login` or `ANTHROPIC_API_KEY`.

1. **API shape check first (cheap, no AWS):**

   ```
   CHAOS_PILOT_LIVE_LLM=1 python scripts/agent_smoke.py --dry-api
   ```

   This sends **two** small real requests with the agent's exact request shape:
   - Request 1: system prompt and tools with `cache_control`, `tool_choice: auto`, adaptive
     thinking and effort. It asks the model to call `list_services`.
   - Request 2: sends back the full assistant content (thinking blocks included) plus a
     canned tool result.

   Two requests because the thinking pass-back can only be tested on a second turn. It prints
   the stop reasons, block types and token usage (including cache write and read), and
   validates any `submit_findings` input against the strict schema. If the API rejects
   anything (forced tool choice, thinking settings, the strict schema, the pass-back), it
   fails here, before a full run.
2. **Full run against a real environment** (read-only AWS):

   ```
   CHAOS_PILOT_LIVE_LLM=1 python scripts/agent_smoke.py --env staging \
       --problem "checkout keeps failing since 10 AM" [--services checkout-api]
   ```

   It prints the Findings, the tool trace, the fix the planner would propose (nothing is
   executed) and the token usage.

## Known limits

- **Rollback targets.** ECS keeps only the current deployments in `describe_services`. After a
  bad rollout has fully replaced the old one, the earlier steady revision is no longer visible
  there, and the planner escalates instead of guessing (rule 17). Check this against real
  ECS; a future change could read steady-state evidence from service events.
- **Injection detection** is a pattern list. It helps; it is not a guarantee. The real
  protections are elsewhere: the planner takes no parameters from text, policy v2 decides, and
  a human approves.
