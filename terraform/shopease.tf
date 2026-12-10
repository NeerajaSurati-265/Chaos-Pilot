# ShopEase environments, added alongside the existing test workload (nothing above is
# renamed or moved). Off by default: with shopease_envs = [] nothing is created.
#   terraform apply -var 'shopease_envs=["staging"]'          # one environment
#   terraform apply -var 'shopease_envs=["prod","staging"]'   # both
# Push images first (see shopease/README.md), and destroy after each session.

variable "shopease_envs" {
  description = "ShopEase environments to create: any of prod, staging."
  type        = set(string)
  default     = []

  validation {
    condition     = alltrue([for e in var.shopease_envs : contains(["prod", "staging"], e)])
    error_message = "shopease_envs may only contain prod and staging."
  }
}

module "shopease" {
  source   = "./shopease"
  for_each = var.shopease_envs

  env                = each.key
  aws_region         = var.aws_region
  vpc_id             = aws_vpc.chaos_pilot.id
  public_subnet_ids  = [aws_subnet.public.id, aws_subnet.public_b.id]
  private_subnet_ids = [aws_subnet.private.id, aws_subnet.private_b.id]
  # Service-to-service calls reach the ALB from the NAT instance's public IP.
  # If the NAT instance is replaced, its IP changes: apply again.
  api_source_cidrs = ["${aws_instance.nat.public_ip}/32"]
}

output "shopease_urls" {
  description = "Shop URL per environment."
  value       = { for env, shop in module.shopease : env => shop.frontend_url }
}

output "shopease_ecr_repository_urls" {
  description = "Per environment: service -> ECR repository URL."
  value       = { for env, shop in module.shopease : env => shop.ecr_repository_urls }
}
