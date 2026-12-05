variable "trusted_principal_arn" {
  description = "ARN of the principal that runs Chaos-Pilot (role, user or account root)."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-zA-Z-]*:iam::[0-9]{12}:.+", var.trusted_principal_arn))
    error_message = "trusted_principal_arn must be an IAM ARN."
  }
}

variable "external_id" {
  description = "Per-customer External ID required on every AssumeRole."
  type        = string
  sensitive   = true

  validation {
    condition     = length(var.external_id) >= 2 && length(var.external_id) <= 1224
    error_message = "external_id must be 2-1224 characters."
  }
}

variable "name_prefix" {
  description = "Prefix for role names."
  type        = string
  default     = "ChaosPilot"
}

variable "create_remediate_role" {
  description = "Create the optional remediate role (ecs:UpdateService, ec2:AuthorizeSecurityGroupIngress on chaos-pilot:managed=true resources)."
  type        = bool
  default     = false
}

variable "create_chaos_role" {
  description = "Create the optional chaos role (fault injection on env=staging|sandbox resources only)."
  type        = bool
  default     = false
}

variable "max_session_duration" {
  description = "Max STS session length in seconds."
  type        = number
  default     = 3600
}
