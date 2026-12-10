variable "env" {
  description = "Environment name. One module instance per environment."
  type        = string

  validation {
    condition     = contains(["prod", "staging"], var.env)
    error_message = "env must be prod or staging."
  }
}

variable "aws_region" {
  description = "Region, used by the awslogs driver and the cart service."
  type        = string
}

variable "vpc_id" {
  description = "VPC to run in (the existing project VPC)."
  type        = string
}

variable "public_subnet_ids" {
  description = "Public subnets for the ALB (two AZs)."
  type        = list(string)

  validation {
    condition     = length(var.public_subnet_ids) >= 2
    error_message = "An ALB needs subnets in at least two AZs."
  }
}

variable "private_subnet_ids" {
  description = "Private subnets for the tasks (outbound through the existing NAT instance)."
  type        = list(string)
}

variable "api_source_cidrs" {
  description = <<-EOT
    Source CIDRs allowed to use the /api/* path rules. Services call each other through the
    ALB, and their traffic arrives from the NAT instance's public IP, so pass "<nat ip>/32".
    Anyone else reaching /api/* gets the shop's default (frontend) rule instead.
  EOT
  type        = list(string)

  validation {
    condition     = length(var.api_source_cidrs) >= 1 && length(var.api_source_cidrs) <= 4
    error_message = "Give 1 to 4 CIDRs (an ALB rule allows 5 condition values in total)."
  }
}

variable "alb_ingress_cidrs" {
  description = "Who may open the shop over HTTP."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "image_tag" {
  description = "Image tag pushed to every ECR repository."
  type        = string
  default     = "v1.4.2"
}

variable "service_version" {
  description = "SERVICE_VERSION reported in logs and /health."
  type        = string
  default     = "v1.4.2"
}

variable "task_cpu" {
  description = "Fargate CPU units per task (256 is the smallest)."
  type        = number
  default     = 256
}

variable "task_memory" {
  description = "Fargate memory (MiB) per task (512 is the smallest for 256 CPU)."
  type        = number
  default     = 512
}

variable "desired_count" {
  description = "Tasks per service."
  type        = number
  default     = 1
}

variable "use_fargate_spot" {
  description = "Run tasks on Fargate Spot (cheaper; tasks can be interrupted)."
  type        = bool
  default     = true
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention."
  type        = number
  default     = 7
}

variable "health_check_path" {
  description = <<-EOT
    Target group health check path. /health/live (process up) by default, so an outage in
    one service does not get every caller's tasks replaced. /health is the deep check.
  EOT
  type        = string
  default     = "/health/live"
}

variable "extra_tags" {
  description = "Extra tags merged into every resource."
  type        = map(string)
  default     = {}
}
