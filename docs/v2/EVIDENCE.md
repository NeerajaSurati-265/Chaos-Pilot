# Evidence tools (M3)

Read-only tools that the investigation agent (M4) will call to collect live evidence from
AWS. They live in `chaos_pilot/evidence/`. They are **internal**: they are not exposed over
MCP (spec §9), and no agent or LLM uses them yet.

Status (11 Dec 2026): built and tested with stubbed AWS responses (`botocore.stub.Stubber`).
**Never run against real AWS yet.**

## How the agent will use them

```python
from chaos_pilot.evidence.client import ReadOnlyAws
from chaos_pilot.evidence.scope import Scope
from chaos_pilot.evidence.tools import REGISTRY, run_tool

scope = Scope.from_config(config, "staging", minutes=60)       # fixed window, one env
tools = REGISTRY.tool_definitions()                            # Claude tool-use definitions
result = run_tool("get_logs", {"service": "payments-api", "minutes": 30}, scope,
                  aws=ReadOnlyAws(scope.region), audit=audit_log)
```

`run_tool()` **never raises**, so one failing tool cannot end the agent loop. In order, it:

1. validates the arguments;
2. clamps numbers to their bounds and says so in `notes`;
3. runs the tool;
4. turns any failure into an error result;
5. **redacts the whole result** (`evidence/redact.py`);
6. **then** truncates it. Redacting first means a cut can never split a secret and leave a
   piece the redaction pattern no longer recognises;
7. writes one `tool_call` audit event.

## Scope

Tools only look at what `chaos-pilot.yaml` lists for **one environment**:

```yaml
environments:
  staging:
    tier: staging
    cluster: shopease-staging
    services: [frontend, catalog-api, cart-api, checkout-api, payments-api]
    region: ap-south-1          # optional; default: your AWS profile's region, else ap-south-1
```

- An environment without `cluster` or `services` can't be investigated.
- A service that isn't listed gets an `OutOfScope` error, and no AWS call is made.
- The time window is fixed once, when the `Scope` is created, from a clock passed in. Tools
  never read the wall clock.

## Result shape

Every result is plain JSON:

```json
{
  "tool": "get_logs",
  "scope": {"env": "staging", "region": "ap-south-1", "cluster": "shopease-staging",
            "services": ["..."], "window_start": "...", "window_end": "..."},
  "collected_at": "2026-12-11T10:00:00+00:00",
  "untrusted": true,
  "items": [ ... ],          // lists
  "data": { ... },           // objects (either or both)
  "truncated": false,
  "notes": ["minutes clamped from 600 to 60", "log group /shopease/staging/payments-api"]
}
```

On failure, `items`/`data` are replaced by:

```json
"error": {"code": "AccessDenied", "message": "...",
          "hint": "The read-only role needs logs:FilterLogEvents (see deploy/customer-role/readonly.yaml)."}
```

| Error code | When |
|---|---|
| `AccessDenied` | AWS refused; the hint names the IAM action. |
| `Throttled` | AWS rate limit; retry later with a smaller window. |
| `NotFound` | Cluster, service, revision or target group not found. |
| `OutOfScope` | Service not in the scope; no AWS call made. |
| `InvalidArgument`, `UnknownTool` | Bad call from the agent. |
| `NoLogs`, `NoLoadBalancer` | The service has no awslogs config / no target group. |
| `AwsUnavailable`, `AwsError` | Network/timeout, or any other AWS error. |
| `NotAllowed` | A non-read operation was attempted (should never happen). |
| `InternalError` | A bug in a tool; the details are logged, not returned. |

Results are **data**, marked `untrusted: true`. M4 will wrap them as untrusted evidence in
the prompt. Nothing in them can authorize anything.

## Tools

Bounds are clamped, not rejected. Every result is also capped at `max_chars` in total, and
each string at a per-tool length (default 1000).

| Tool | Returns | Bounds | AWS operations → IAM action |
|---|---|---|---|
| `list_services()` | running/desired/pending, task definition, launch type, configured-but-missing services | services in scope | ecs DescribeServices → `ecs:DescribeServices` |
| `get_service_events(service, limit)` | event messages, newest first | limit 1–50 (default 20) | ecs DescribeServices |
| `get_stopped_tasks(service, limit)` | stop code, stopped reason, container exit codes/reasons, task definition, times | limit 1–20 (default 10) | ecs ListTasks, DescribeTasks → `ecs:ListTasks`, `ecs:DescribeTasks` |
| `get_recent_deployments(service)` | deployments (status, rollout state, counts, times, `reached_steady_state`) + 5 latest revisions | 10 deployments | ecs DescribeServices, ListTaskDefinitions → `ecs:ListTaskDefinitions` |
| `diff_task_definitions(service, from_rev?, to_rev?)` | image, env var **names** added/removed/value changed (**values never returned**), secret names, task/container cpu & memory, ports, health check, command changed | default: current vs the previous existing revision | ecs DescribeServices, ListTaskDefinitions, DescribeTaskDefinition → `ecs:DescribeTaskDefinition` |
| `get_logs(service, minutes, filter?, limit)` | log lines (time, stream, message), oldest first, the newest `limit` kept | minutes 1–60 (15), limit 1–200 (100), filter ≤ 200 chars, ≤ 5 pages, 1000 chars per line | ecs DescribeServices + DescribeTaskDefinition (awslogs group), logs FilterLogEvents → `logs:FilterLogEvents` |
| `get_metrics(service, metric, minutes)` | datapoints; metric ∈ `cpu`, `memory` (AWS/ECS, avg+max), `alb_5xx`, `latency_p95`, `request_count` (AWS/ApplicationELB, TG+LB dims), `running_tasks` (ECS/ContainerInsights) | minutes 5–180 (60); 60 s period up to 60 min, else 300 s | cloudwatch GetMetricData → `cloudwatch:GetMetricData`; elbv2 DescribeTargetGroups → `elasticloadbalancing:DescribeTargetGroups` |
| `get_alarm_history(minutes)` | state changes of alarms on the in-scope cluster / target groups / load balancers, newest first, + their current state | minutes 5–180 (60), ≤ 5 pages | cloudwatch DescribeAlarms, DescribeAlarmHistory → `cloudwatch:DescribeAlarms`, `cloudwatch:DescribeAlarmHistory` |
| `get_target_health(service)` | per target: state, reason, description; health check settings | 50 targets | elbv2 DescribeTargetGroups, DescribeTargetHealth → `elasticloadbalancing:DescribeTargetHealth` |
| `describe_security_group_rules(service)` | inbound/outbound rules of the task SGs | 100 rules | ec2 DescribeSecurityGroups → `ec2:DescribeSecurityGroups` |
| `check_path(from_service, to_service, port?)` | `allowed` / `blocked` / `unknown` + the deciding rules, for the direct path and the path via the target's load balancer | port 1–65535 (default: target container port) | ecs ListTasks/DescribeTasks (task IPs), ec2 DescribeSecurityGroups, elbv2 DescribeTargetGroups/DescribeLoadBalancers/DescribeListeners → `elasticloadbalancing:Describe*` |
| `get_recent_changes(minutes)` | write API calls (CloudTrail) touching the in-scope cluster, services, task families, SGs or target groups: time, event, who, resources, request parameters | minutes 5–180 (60), ≤ 5 pages of 50 | cloudtrail LookupEvents (ReadOnly=false) → `cloudtrail:LookupEvents` |

**IAM:** every action above is already granted by the ReadOnly role
(`deploy/customer-role/readonly.yaml`, `terraform/chaos_pilot_roles/`), through
`ecs:Describe*`, `ecs:List*`, `elasticloadbalancing:Describe*` and the named logs,
cloudwatch, ec2 and cloudtrail actions. **No permission was added in M3.**
`tests/evidence/test_readonly.py` fails if a new operation is used that the role doesn't
grant.

## Read-only, enforced twice

1. `ReadOnlyAws.call()` (`client.py`) accepts only operations that both start with
   `describe_`/`list_`/`get_`/`filter_`/`lookup_` **and** are on `ALLOWED_OPERATIONS`.
   Anything else raises `NotReadOnly` before a client is even created. Pagination is manual,
   so no paginator object is used.
2. A static AST test checks that no other evidence module imports boto3/botocore or
   `make_client`, and that every `aws.call(...)` / `aws.pages(...)` names a literal
   allow-listed operation.

## Secrets

- Every result passes through `redact_value()` before it's returned or truncated. Tests
  plant AWS keys, passwords, connection strings, JWTs, emails and card numbers in log lines,
  error messages and CloudTrail parameters, and check that none survives.
- `diff_task_definitions` compares environment values internally but **never returns
  them**, only the names.
- `get_recent_changes` replaces the `value` of every `{name, value}` pair in request
  parameters with `[hidden]`. These are container env vars, which the key-based redactor
  can't recognise, since the key is just `value`.
- Audit events record the tool arguments (redacted by the audit log), item count, clamps,
  truncation, number of redactions, duration and error code.

## Known limits (check against real AWS)

- **check_path** looks at security groups only, not NACLs, route tables, NAT or app
  config. ShopEase services call each other through the internet-facing ALB, so traffic
  arrives from the NAT's public IP. SG data can't show that, so the "source to load
  balancer" leg is `unknown`. The direct path is `blocked` by design: the tasks SG only
  allows the ALB.
- **running_tasks** needs ECS Container Insights, which is off in ShopEase. The tool says
  so when there is no data; use `list_services` for current counts.
- **CloudTrail** lags 5–15 minutes. Matching to scope is by cluster name, task family, SG
  id, target group ARN and service ARN.
- **ECS** keeps stopped tasks for about an hour.
- **Alarms** count as in scope if they are on the cluster, or on the target groups or load
  balancers of the services in scope. The shared ALB means LB-wide alarms are included.
