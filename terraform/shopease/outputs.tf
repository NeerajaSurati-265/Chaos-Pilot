output "frontend_url" {
  description = "Open the shop here."
  value       = local.alb_url
}

output "alb_dns_name" {
  value = aws_lb.this.dns_name
}

output "alb_arn_suffix" {
  description = "For CloudWatch ALB metrics (LoadBalancer dimension)."
  value       = aws_lb.this.arn_suffix
}

output "cluster_name" {
  value = aws_ecs_cluster.this.name
}

output "service_names" {
  value = { for name, svc in aws_ecs_service.this : name => svc.name }
}

output "ecr_repository_urls" {
  description = "Push each service image here with tag var.image_tag."
  value       = { for name, repo in aws_ecr_repository.this : name => repo.repository_url }
}

output "log_group_names" {
  value = { for name, group in aws_cloudwatch_log_group.this : name => group.name }
}

output "target_group_arns" {
  value = { for name, tg in aws_lb_target_group.this : name => tg.arn }
}

output "cart_table_name" {
  value = aws_dynamodb_table.carts.name
}
