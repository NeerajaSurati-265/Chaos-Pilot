# Chaos-Pilot IAM roles. Same permissions as deploy/customer-role/*.yaml (CloudFormation).
# Standalone module: the root terraform/ configuration does not call it.

data "aws_iam_policy_document" "trust" {
  statement {
    sid     = "TrustChaosPilotWithExternalId"
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "AWS"
      identifiers = [var.trusted_principal_arn]
    }

    condition {
      test     = "StringEquals"
      variable = "sts:ExternalId"
      values   = [var.external_id]
    }
  }
}

locals {
  # Belt and braces on the roles that can change things.
  never_actions = [
    "ecs:Delete*",
    "ecs:DeregisterTaskDefinition",
    "ec2:Delete*",
    "ec2:Terminate*",
    "elasticloadbalancing:Delete*",
    "logs:Delete*",
    "cloudwatch:Delete*",
    "iam:*",
    "s3:Put*",
    "s3:Delete*",
    "dynamodb:*",
    "rds:*",
  ]
}

# ---------------------------------------------------------------- read-only (required)

data "aws_iam_policy_document" "readonly" {
  statement {
    sid    = "ReadOnlyEvidence"
    effect = "Allow"
    actions = [
      "ecs:Describe*",
      "ecs:List*",
      "logs:FilterLogEvents",
      "logs:GetLogEvents",
      "cloudwatch:GetMetricData",
      "cloudwatch:DescribeAlarms",
      "cloudwatch:DescribeAlarmHistory",
      "elasticloadbalancing:Describe*",
      "ec2:DescribeSecurityGroups",
      "ec2:DescribeSecurityGroupRules",
      "cloudtrail:LookupEvents",
    ]
    # These Describe/List/Get APIs do not support resource-level restrictions.
    resources = ["*"]
  }
}

resource "aws_iam_role" "readonly" {
  name                 = "${var.name_prefix}ReadOnly"
  description          = "Chaos-Pilot read-only investigation role"
  assume_role_policy   = data.aws_iam_policy_document.trust.json
  max_session_duration = var.max_session_duration

  tags = {
    "chaos-pilot:role" = "readonly"
  }
}

resource "aws_iam_role_policy" "readonly" {
  name   = "ChaosPilotReadOnly"
  role   = aws_iam_role.readonly.id
  policy = data.aws_iam_policy_document.readonly.json
}

# ---------------------------------------------------------------- remediate (optional)

data "aws_iam_policy_document" "remediate" {
  statement {
    sid       = "UpdateManagedEcsServices"
    effect    = "Allow"
    actions   = ["ecs:UpdateService"]
    resources = ["*"]

    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/chaos-pilot:managed"
      values   = ["true"]
    }
  }

  statement {
    sid       = "RestoreRulesOnManagedSecurityGroups"
    effect    = "Allow"
    actions   = ["ec2:AuthorizeSecurityGroupIngress"]
    resources = ["*"]

    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/chaos-pilot:managed"
      values   = ["true"]
    }
  }

  statement {
    sid       = "NeverDestructiveIamOrData"
    effect    = "Deny"
    actions   = local.never_actions
    resources = ["*"]
  }
}

resource "aws_iam_role" "remediate" {
  count = var.create_remediate_role ? 1 : 0

  name                 = "${var.name_prefix}Remediate"
  description          = "Chaos-Pilot remediation role (tag-scoped)"
  assume_role_policy   = data.aws_iam_policy_document.trust.json
  max_session_duration = var.max_session_duration

  tags = {
    "chaos-pilot:role" = "remediate"
  }
}

resource "aws_iam_role_policy" "remediate" {
  count = var.create_remediate_role ? 1 : 0

  name   = "ChaosPilotRemediate"
  role   = aws_iam_role.remediate[0].id
  policy = data.aws_iam_policy_document.remediate.json
}

# ---------------------------------------------------------------- chaos (optional)
# Not yet included (planned for M7): ecs:RegisterTaskDefinition and iam:PassRole.

data "aws_iam_policy_document" "chaos" {
  statement {
    sid    = "InjectFaultsInStagingOrSandboxOnly"
    effect = "Allow"
    actions = [
      "ecs:UpdateService",
      "ecs:StopTask",
      "ec2:RevokeSecurityGroupIngress",
      "ec2:AuthorizeSecurityGroupIngress",
    ]
    resources = ["*"]

    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/env"
      values   = ["staging", "sandbox"]
    }
  }

  statement {
    sid       = "NeverDestructiveIamOrData"
    effect    = "Deny"
    actions   = local.never_actions
    resources = ["*"]
  }
}

resource "aws_iam_role" "chaos" {
  count = var.create_chaos_role ? 1 : 0

  name                 = "${var.name_prefix}Chaos"
  description          = "Chaos-Pilot fault injection role (staging/sandbox tags only)"
  assume_role_policy   = data.aws_iam_policy_document.trust.json
  max_session_duration = var.max_session_duration

  tags = {
    "chaos-pilot:role" = "chaos"
  }
}

resource "aws_iam_role_policy" "chaos" {
  count = var.create_chaos_role ? 1 : 0

  name   = "ChaosPilotChaos"
  role   = aws_iam_role.chaos[0].id
  policy = data.aws_iam_policy_document.chaos.json
}
