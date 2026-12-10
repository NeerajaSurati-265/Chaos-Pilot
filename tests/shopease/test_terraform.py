"""Static checks on terraform/shopease (no AWS; `terraform validate` is run separately)."""
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "terraform" / "shopease"


def tf(name: str) -> str:
    return (MODULE / name).read_text()


def all_tf() -> str:
    return "\n".join(p.read_text() for p in sorted(MODULE.glob("*.tf")))


def block(text: str, header: str) -> str:
    """Body of the first `header {` block, matched by brace depth."""
    start = text.index(header)
    depth = 0
    for i in range(text.index("{", start), len(text)):
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        if depth == 0:
            return text[start:i + 1]
    raise AssertionError(f"unclosed block {header}")


def module_services() -> set[str]:
    services = block(tf("main.tf"), "services = {")
    return set(re.findall(r"^    ([a-z-]+) = \{", services, re.M))


def test_module_runs_the_same_five_services_as_compose():
    compose = yaml.safe_load((ROOT / "shopease" / "docker-compose.yml").read_text())
    compose_services = set(compose["services"]) - {"loadgen"}
    assert module_services() == compose_services
    assert len(compose_services) == 5


def test_every_task_definition_uses_awslogs_with_its_own_log_group():
    text = all_tf()
    task_defs = re.findall(r'resource "aws_ecs_task_definition" "(\w+)"', text)
    assert task_defs == ["this"]                         # one definition, for every service
    td = block(text, 'resource "aws_ecs_task_definition" "this"')
    assert "for_each = local.services" in td
    assert 'logDriver = "awslogs"' in td
    assert "aws_cloudwatch_log_group.this[each.key].name" in td
    assert "awslogs-region" in td and "awslogs-stream-prefix" in td
    # No other container definitions anywhere in the module.
    assert text.count("container_definitions") == 1


def test_log_groups_per_service_with_seven_day_retention():
    groups = block(tf("main.tf"), 'resource "aws_cloudwatch_log_group" "this"')
    assert "for_each = local.services" in groups
    assert 'name              = "/shopease/${var.env}/${each.key}"' in groups
    assert "retention_in_days = var.log_retention_days" in groups
    assert re.search(r'variable "log_retention_days" \{[^}]*default\s+= 7', tf("variables.tf"))


def test_smallest_fargate_spot_tasks_one_each():
    variables = tf("variables.tf")
    for name, value in (("task_cpu", "256"), ("task_memory", "512"), ("desired_count", "1"),
                        ("use_fargate_spot", "true")):
        assert re.search(rf'variable "{name}" \{{[^}}]*default\s+= {value}\b', variables), name
    service = block(tf("ecs.tf"), 'resource "aws_ecs_service" "this"')
    assert 'var.use_fargate_spot ? "FARGATE_SPOT" : "FARGATE"' in service
    assert "assign_public_ip = false" in service
    assert '["FARGATE", "FARGATE_SPOT"]' in tf("ecs.tf")


def test_alb_frontend_default_and_api_path_rules_with_health_checks():
    alb = tf("alb.tf")
    listener = block(alb, 'resource "aws_lb_listener" "http"')
    assert 'aws_lb_target_group.this["frontend"].arn' in listener
    rule = block(alb, 'resource "aws_lb_listener_rule" "api"')
    assert "for_each = local.api_services" in rule
    assert "path_pattern" in rule and "source_ip" in rule
    paths = re.findall(r'path     = "(/api/[a-z]+/\*)"', tf("main.tf"))
    assert sorted(paths) == ["/api/cart/*", "/api/catalog/*", "/api/checkout/*",
                             "/api/payments/*"]
    tg = block(alb, 'resource "aws_lb_target_group" "this"')
    assert "path                = var.health_check_path" in tg
    assert re.search(r'variable "health_check_path" \{.*?default\s+= "/health/live"',
                     tf("variables.tf"), re.S)


def test_api_path_rules_match_the_service_routes():
    """Each API serves under the prefix its ALB rule forwards, including liveness."""
    from tests.shopease.conftest import Shop
    from fastapi.testclient import TestClient

    shop = Shop()
    for app, prefix in ((shop.catalog, "/api/catalog"), (shop.cart, "/api/cart"),
                        (shop.checkout, "/api/checkout"), (shop.payments, "/api/payments")):
        assert TestClient(app).get(f"{prefix}/health/live").status_code == 200


def test_tags_on_every_resource():
    main = tf("main.tf")
    tags = block(main, "tags = merge(var.extra_tags, {")
    assert "env                   = var.env" in tags
    assert 'app                   = "shopease"' in tags
    assert '"chaos-pilot:managed" = "true"' in tags
    text = all_tf()
    taggable = re.findall(r'resource "(aws_(?:ecr_repository|cloudwatch_log_group|dynamodb_table|'
                          r'iam_role|security_group|lb|lb_target_group|lb_listener|'
                          r'lb_listener_rule|ecs_cluster|ecs_task_definition|ecs_service))" '
                          r'"(\w+)"', text)
    assert len(taggable) >= 14
    for kind, name in taggable:
        body = block(text, f'resource "{kind}" "{name}"')
        assert re.search(r"^\s+tags\s+= (merge\()?local\.tags", body, re.M), (kind, name)
    service = block(tf("ecs.tf"), 'resource "aws_ecs_service" "this"')
    assert 'propagate_tags                    = "SERVICE"' in service


def test_dynamodb_cart_table_is_on_demand_and_wired_to_cart_api():
    table = block(tf("main.tf"), 'resource "aws_dynamodb_table" "carts"')
    assert 'billing_mode = "PAY_PER_REQUEST"' in table
    assert 'hash_key     = "session_id"' in table
    assert "CART_TABLE = aws_dynamodb_table.carts.name" in tf("main.tf")
    policy = block(tf("iam.tf"), 'data "aws_iam_policy_document" "cart"')
    assert "resources = [aws_dynamodb_table.carts.arn]" in policy
    assert "dynamodb:*" not in policy


def test_container_env_has_every_required_service_url():
    main = tf("main.tf")
    services = block(main, "services = {")
    frontend = block(services, "frontend = {")
    checkout = block(services, "checkout-api = {")
    for var in ("CATALOG_URL", "CART_URL", "CHECKOUT_URL"):
        assert f"{var}" in frontend
    for var in ("CART_URL", "PAYMENTS_URL"):
        assert var in checkout
    assert "SERVICE_VERSION  = var.service_version" in main


def test_root_wiring_is_off_by_default_and_budget_is_five_dollars():
    root = (ROOT / "terraform" / "shopease.tf").read_text()
    assert re.search(r'variable "shopease_envs" \{[^}]*default\s+= \[\]', root)
    assert "for_each = var.shopease_envs" in root
    assert "aws_instance.nat.public_ip" in root
    budget_root = (ROOT / "terraform" / "budget.tf").read_text()
    assert 'count  = var.budget_alert_email == "" ? 0 : 1' in budget_root
    assert "monthly_limit_usd = 5" in budget_root
    budget = (ROOT / "terraform" / "budget" / "main.tf").read_text()
    assert 'budget_type  = "COST"' in budget and 'time_unit    = "MONTHLY"' in budget


@pytest.mark.parametrize("name", ["alb.tf", "ecs.tf", "iam.tf", "main.tf"])
def test_no_destroy_protection_or_retained_resources_block_teardown(name):
    """Everything is destroyed after each session, so nothing may block `destroy`."""
    text = tf(name)
    assert "prevent_destroy" not in text
    assert "enable_deletion_protection = true" not in text
