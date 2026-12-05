output "readonly_role_arn" {
  description = "Give this ARN and the External ID to Chaos-Pilot."
  value       = aws_iam_role.readonly.arn
}

output "remediate_role_arn" {
  description = "Remediate role ARN, or null when not created."
  value       = one(aws_iam_role.remediate[*].arn)
}

output "chaos_role_arn" {
  description = "Chaos role ARN, or null when not created."
  value       = one(aws_iam_role.chaos[*].arn)
}
