"""Static checks on the CloudFormation role templates (layer 1). No AWS calls.

The real IAM behaviour (AccessDenied on Delete* or untagged resources) is an owner-run
test against AWS (PROJECT_CONTEXT_V2 section 12); these tests pin what the templates grant.
"""
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "deploy" / "customer-role"
TF_MAIN = ROOT / "terraform" / "chaos_pilot_roles" / "main.tf"


class CfnLoader(yaml.SafeLoader):
    """SafeLoader that turns CloudFormation short tags (!Ref, !Sub, !GetAtt...) into dicts."""


def _cfn_tag(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node)
    else:
        value = loader.construct_mapping(node)
    return {f"!{suffix}": value}


CfnLoader.add_multi_constructor("!", _cfn_tag)


def load(name):
    return yaml.load((TEMPLATES / name).read_text(), Loader=CfnLoader)


def role(template):
    [res] = [r for r in template["Resources"].values() if r["Type"] == "AWS::IAM::Role"]
    return res["Properties"]


def statements(template):
    props = role(template)
    return [s for p in props["Policies"] for s in p["PolicyDocument"]["Statement"]]


def as_list(value):
    return value if isinstance(value, list) else [value]


def allowed_actions(template):
    return [a for s in statements(template) if s["Effect"] == "Allow" for a in as_list(s["Action"])]


ALL = ["readonly.yaml", "remediate.yaml", "chaos.yaml"]
DANGEROUS = re.compile(r"^\*$|^iam:|^s3:Put|^s3:Delete|^dynamodb:|^rds:|Delete|Terminate|PassRole|"
                       r"^ecs:RegisterTaskDefinition$|^\w+:\*$")


@pytest.mark.parametrize("name", ALL)
def test_trust_requires_external_id_and_named_principal(name):
    template = load(name)
    params = template["Parameters"]
    assert params["ExternalId"]["NoEcho"] is True
    assert params["ExternalId"]["MinLength"] == 2
    assert params["ExternalId"]["MaxLength"] == 1224

    props = role(template)
    assert props["MaxSessionDuration"] == 3600
    [trust] = props["AssumeRolePolicyDocument"]["Statement"]
    assert trust["Effect"] == "Allow"
    assert trust["Action"] == "sts:AssumeRole"
    assert trust["Principal"] == {"AWS": {"!Ref": "TrustedPrincipalArn"}}
    assert trust["Condition"] == {"StringEquals": {"sts:ExternalId": {"!Ref": "ExternalId"}}}
    assert "RoleArn" in template["Outputs"]


@pytest.mark.parametrize("name", ALL)
def test_no_allow_statement_grants_anything_dangerous(name):
    bad = [a for a in allowed_actions(load(name)) if DANGEROUS.search(a)]
    assert bad == []


def test_readonly_role_is_exactly_the_read_list():
    actions = allowed_actions(load("readonly.yaml"))
    assert sorted(actions) == sorted([
        "ecs:Describe*", "ecs:List*",
        "logs:FilterLogEvents", "logs:GetLogEvents",
        "cloudwatch:GetMetricData", "cloudwatch:DescribeAlarms", "cloudwatch:DescribeAlarmHistory",
        "elasticloadbalancing:Describe*",
        "ec2:DescribeSecurityGroups", "ec2:DescribeSecurityGroupRules",
        "cloudtrail:LookupEvents",
    ])
    verbs = {a.split(":", 1)[1] for a in actions}
    assert all(re.match(r"(Describe|List|Get|Filter|Lookup)", v) for v in verbs)


def test_remediate_role_allows_only_two_actions_each_tag_scoped():
    allows = [s for s in statements(load("remediate.yaml")) if s["Effect"] == "Allow"]
    assert sorted(a for s in allows for a in as_list(s["Action"])) == [
        "ec2:AuthorizeSecurityGroupIngress", "ecs:UpdateService",
    ]
    for s in allows:
        assert s["Condition"] == {
            "StringEquals": {"aws:ResourceTag/chaos-pilot:managed": "true"}
        }


def test_chaos_role_is_scoped_to_staging_and_sandbox_tags():
    allows = [s for s in statements(load("chaos.yaml")) if s["Effect"] == "Allow"]
    assert allows
    for s in allows:
        assert s["Condition"] == {"StringEquals": {"aws:ResourceTag/env": ["staging", "sandbox"]}}
    actions = {a for s in allows for a in as_list(s["Action"])}
    assert actions == {
        "ecs:UpdateService", "ecs:StopTask",
        "ec2:RevokeSecurityGroupIngress", "ec2:AuthorizeSecurityGroupIngress",
    }
    # Deliberately left out until M7 (owner decision).
    assert "ecs:RegisterTaskDefinition" not in actions
    assert "iam:PassRole" not in actions


@pytest.mark.parametrize("name", ["remediate.yaml", "chaos.yaml"])
def test_changing_roles_carry_an_explicit_deny(name):
    denies = [s for s in statements(load(name)) if s["Effect"] == "Deny"]
    actions = {a for s in denies for a in as_list(s["Action"])}
    assert {"iam:*", "dynamodb:*", "rds:*", "s3:Put*", "s3:Delete*", "ecs:Delete*",
            "ec2:Delete*"} <= actions


def test_terraform_module_grants_the_same_actions():
    # Comment lines mention the M7 actions on purpose; only code counts here.
    tf = "\n".join(
        line for line in TF_MAIN.read_text().splitlines() if not line.lstrip().startswith("#")
    )
    for name in ALL:
        for action in set(allowed_actions(load(name))):
            assert f'"{action}"' in tf, f"{action} from {name} missing in {TF_MAIN.name}"
    assert "sts:ExternalId" in tf
    assert "aws:ResourceTag/chaos-pilot:managed" in tf
    assert "aws:ResourceTag/env" in tf
    assert "RegisterTaskDefinition" not in tf
    assert "PassRole" not in tf
