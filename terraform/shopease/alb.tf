resource "aws_security_group" "alb" {
  name        = "${local.name}-alb"
  description = "ShopEase ${var.env} load balancer"
  vpc_id      = var.vpc_id

  ingress {
    description = "HTTP from shoppers"
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = var.alb_ingress_cidrs
  }

  egress {
    description = "To tasks"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = merge(local.tags, { Name = "${local.name}-alb" })
}

resource "aws_lb" "this" {
  name                       = local.name
  internal                   = false
  load_balancer_type         = "application"
  security_groups            = [aws_security_group.alb.id]
  subnets                    = var.public_subnet_ids
  idle_timeout               = 30
  drop_invalid_header_fields = true

  tags = merge(local.tags, { Name = local.name })
}

resource "aws_lb_target_group" "this" {
  for_each = local.services

  name                 = "${local.name}-${each.key}"
  port                 = 8000
  protocol             = "HTTP"
  target_type          = "ip"
  vpc_id               = var.vpc_id
  deregistration_delay = 10

  health_check {
    path                = var.health_check_path
    matcher             = "200"
    interval            = 15
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }

  tags = merge(local.tags, { Name = "${local.name}-${each.key}" })
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.this.arn
  port              = 80
  protocol          = "HTTP"

  # The frontend is the default: every path not matched by an API rule.
  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.this["frontend"].arn
  }

  tags = local.tags
}

# /api/<name>/* goes to that API, but only for calls from the services themselves
# (they leave through the NAT instance), so the APIs are not open to the internet.
resource "aws_lb_listener_rule" "api" {
  for_each = local.api_services

  listener_arn = aws_lb_listener.http.arn
  priority     = each.value.priority

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.this[each.key].arn
  }

  condition {
    path_pattern {
      values = [each.value.path]
    }
  }

  condition {
    source_ip {
      values = var.api_source_cidrs
    }
  }

  tags = local.tags
}
