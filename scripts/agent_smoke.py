"""Owner-only live check of the investigation agent. Costs money; never run by pytest.

    CHAOS_PILOT_LIVE_LLM=1 python scripts/agent_smoke.py --dry-api
        Two small real requests with the agent's exact request shape (system prompt and tools
        with cache_control, tool_choice auto, adaptive thinking, effort), no AWS: the first
        asks the model to call list_services, a canned result is sent back with the full
        assistant content (thinking blocks included), and the second request shows whether
        the API accepts that pass-back. Two requests because the pass-back can only be tested
        on a second turn. Prints stop reasons, block types and token usage.

    CHAOS_PILOT_LIVE_LLM=1 CHAOS_PILOT_V2=true python scripts/agent_smoke.py \\
        --env staging --problem "checkout keeps failing" [--services checkout-api payments-api]
        A full run against a real environment (read-only AWS via the evidence tools): prints
        the findings, the tool trace, the token usage and the fix the planner would propose.

Needs Anthropic credentials (`ant auth login` or ANTHROPIC_API_KEY); the full run also needs
AWS credentials for the read-only role and a chaos-pilot.yaml with the environment.
"""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from chaos_pilot.agent.findings import SUBMIT_TOOL, SubmittedFindings  # noqa: E402
from chaos_pilot.agent.investigator import agent_tools, build_request  # noqa: E402
from chaos_pilot.agent.llm import AnthropicLLM, block_to_dict  # noqa: E402
from chaos_pilot.agent.prompts import render_task  # noqa: E402

DRY_SCOPE = {"env": "smoke", "cluster": "smoke-cluster", "services": ["cart-api"],
             "region": "ap-south-1", "window_start": "2026-12-11T09:00:00+00:00",
             "window_end": "2026-12-11T10:00:00+00:00"}
DRY_PROBLEM = ("This is an API shape check, not a real incident. Call list_services once, then "
               f"call {SUBMIT_TOOL} with no_fault_found true and confidence 0.5, citing call_id c1.")


def _describe(label: str, response) -> None:
    usage = response.usage
    print(f"{label}: stop_reason={response.stop_reason} "
          f"blocks={[b.type for b in response.content]} "
          f"input={usage.input_tokens} output={usage.output_tokens} "
          f"cache_write={getattr(usage, 'cache_creation_input_tokens', 0)} "
          f"cache_read={getattr(usage, 'cache_read_input_tokens', 0)}")


def dry_api(model: str, effort: str) -> int:
    llm = AnthropicLLM()
    tools = agent_tools()
    messages = [{"role": "user", "content": render_task(DRY_PROBLEM, DRY_SCOPE)}]
    first = llm.create(build_request(model, effort, tools, messages), timeout=120)
    _describe("request 1", first)
    uses = [b for b in first.content if b.type == "tool_use"]
    if not uses:
        print("FAIL: no tool call in the first response")
        return 1
    messages.append({"role": "assistant", "content": first.content})
    results = []
    for use in uses:
        if use.name == SUBMIT_TOOL:
            SubmittedFindings.model_validate(use.input)
            print("submit_findings input validated (strict schema accepted)")
            results.append({"type": "tool_result", "tool_use_id": use.id, "content": "received"})
        else:
            body = json.dumps({"tool": use.name, "items": [], "untrusted": True,
                               "notes": ["canned result for the API shape check"]})
            results.append({"type": "tool_result", "tool_use_id": use.id,
                            "content": f'<evidence tool="{use.name}" call_id="c1" '
                                       f'untrusted="true">\n{body}\n</evidence>'})
    messages.append({"role": "user", "content": results})
    second = llm.create(build_request(model, effort, tools, messages), timeout=120)
    _describe("request 2 (thinking blocks passed back)", second)
    for block in second.content:
        if block.type == "tool_use" and block.name == SUBMIT_TOOL:
            SubmittedFindings.model_validate(block.input)
            print("submit_findings input validated (strict schema accepted)")
    print("OK: both requests accepted with the agent's request shape")
    return 0


def full_run(args, model: str, settings) -> int:
    from chaos_pilot.agent.fix_planner import plan_fix
    from chaos_pilot.agent.investigator import Budgets, Investigator
    from chaos_pilot.audit.log import AuditLog
    from chaos_pilot.core.config import load_config
    from chaos_pilot.evidence.client import ReadOnlyAws
    from chaos_pilot.evidence.scope import Scope
    from chaos_pilot.policy.v2 import load_rules

    config = load_config()
    scope = Scope.from_config(config, args.env, minutes=args.minutes)
    if args.services:
        unknown = sorted(set(args.services) - set(scope.services))
        if unknown:
            print(f"Not in scope for {args.env}: {', '.join(unknown)}")
            return 2
    audit = AuditLog(config.audit_log_path)
    aws = ReadOnlyAws(scope.region)
    agent = Investigator(AnthropicLLM(), aws, audit, model=model, effort=settings.effort,
                         budgets=Budgets.from_settings(settings))
    problem = args.problem
    if args.services:
        problem += f"\n(Reporter mentions: {', '.join(args.services)})"
    result = agent.investigate(problem, scope)
    print(json.dumps({"findings": result.findings.model_dump(),
                      "trace": result.trace_summary()}, indent=2, default=str))
    rules = load_rules(config.policy_rules, config)
    plan = plan_fix(result.findings, scope, aws=aws, audit=audit,
                    scale_max_increase=rules.scale.max_increase,
                    scale_max_desired=rules.scale.max_desired,
                    min_confidence=settings.min_fix_confidence)
    print("Proposed fix (nothing is executed):")
    print(json.dumps(plan.model_dump(), indent=2, default=str))
    u = result.findings.usage
    print(f"Usage: {u.requests} requests, {u.total_tokens} tokens (input {u.input_tokens}, "
          f"output {u.output_tokens}, cache read {u.cache_read_input_tokens}, cache write "
          f"{u.cache_creation_input_tokens}), {u.tool_calls} tool calls, {u.seconds} s")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--dry-api", action="store_true", help="API shape check, no AWS")
    parser.add_argument("--env")
    parser.add_argument("--problem")
    parser.add_argument("--services", nargs="*")
    parser.add_argument("--minutes", type=int, default=60)
    parser.add_argument("--model", help="override agent.model")
    args = parser.parse_args(argv)
    if os.getenv("CHAOS_PILOT_LIVE_LLM") != "1":
        print("Refusing to run: this calls the real Claude API (costs money). "
              "Set CHAOS_PILOT_LIVE_LLM=1 to confirm.", file=sys.stderr)
        return 2
    from chaos_pilot.core.config import load_config
    settings = load_config().agent
    model = args.model or settings.model
    print(f"Model: {model}, effort: {settings.effort}")
    if args.dry_api:
        return dry_api(model, settings.effort)
    if not (args.env and args.problem):
        parser.error("--env and --problem are required (or use --dry-api)")
    return full_run(args, model, settings)


if __name__ == "__main__":
    sys.exit(main())
