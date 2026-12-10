# ShopEase on ECS Fargate for one environment (prod or staging).
# Per service: ECR repository, CloudWatch log group, task definition (awslogs), ECS
# service, target group and (for the APIs) an ALB path rule. Plus one ALB, one cluster,
# one DynamoDB cart table. Every resource carries env, app=shopease and the
# chaos-pilot:managed=true tag that the remediate IAM role is scoped to.

locals {
  name    = "shopease-${var.env}"
  alb_url = "http://${aws_lb.this.dns_name}"

  tags = merge(var.extra_tags, {
    env                   = var.env
    app                   = "shopease"
    "chaos-pilot:managed" = "true"
  })

  common_env = {
    SERVICE_VERSION  = var.service_version
    TIMEOUT_MS       = "2000"
    NOISE_INTERVAL_S = "45"
  }

  # path = the ALB path rule for an API (null for the frontend, the listener default).
  services = {
    frontend = {
      path     = null
      priority = null
      env = {
        CATALOG_URL             = local.alb_url
        CART_URL                = local.alb_url
        CHECKOUT_URL            = local.alb_url
        FEATURE_RECOMMENDATIONS = "true"
      }
    }
    catalog-api = {
      path     = "/api/catalog/*"
      priority = 10
      env      = {}
    }
    cart-api = {
      path     = "/api/cart/*"
      priority = 20
      env = {
        CART_TABLE = aws_dynamodb_table.carts.name
        AWS_REGION = var.aws_region
      }
    }
    checkout-api = {
      path     = "/api/checkout/*"
      priority = 30
      env = {
        CART_URL     = local.alb_url
        PAYMENTS_URL = local.alb_url
      }
    }
    payments-api = {
      path     = "/api/payments/*"
      priority = 40
      env      = {}
    }
  }

  api_services = { for name, svc in local.services : name => svc if svc.path != null }
}

resource "aws_ecr_repository" "this" {
  for_each = local.services

  name                 = "${local.name}/${each.key}"
  image_tag_mutability = "MUTABLE"
  force_delete         = true # everything is destroyed after each session

  image_scanning_configuration {
    scan_on_push = true
  }

  tags = merge(local.tags, { Name = "${local.name}-${each.key}" })
}

resource "aws_ecr_lifecycle_policy" "this" {
  for_each   = aws_ecr_repository.this
  repository = each.value.name

  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the 5 newest images"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = 5
      }
      action = { type = "expire" }
    }]
  })
}

resource "aws_cloudwatch_log_group" "this" {
  for_each = local.services

  name              = "/shopease/${var.env}/${each.key}"
  retention_in_days = var.log_retention_days

  tags = merge(local.tags, { Name = "${local.name}-${each.key}" })
}

resource "aws_dynamodb_table" "carts" {
  name         = "${local.name}-carts"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "session_id"

  attribute {
    name = "session_id"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }

  tags = merge(local.tags, { Name = "${local.name}-carts" })
}
