# $5/month AWS Budgets alarm. Created only when an alert email is given:
#   terraform apply -var 'budget_alert_email=you@example.com'

variable "budget_alert_email" {
  description = "Email for the $5 monthly budget alarm. Empty = no budget is created."
  type        = string
  default     = ""
}

module "budget" {
  source = "./budget"
  count  = var.budget_alert_email == "" ? 0 : 1

  alert_email       = var.budget_alert_email
  monthly_limit_usd = 5
}
