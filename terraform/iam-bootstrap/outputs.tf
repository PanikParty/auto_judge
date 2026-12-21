output "lambda_execution_role_arn" {
  description = "Set this as lambda_execution_role_arn in the main module."
  value       = aws_iam_role.lambda.arn
}

output "ec2_role_arn" {
  description = "Set this as ec2_role_arn in the main module."
  value       = aws_iam_role.ec2_client.arn
}

output "ec2_instance_profile_name" {
  description = "Set this as ec2_instance_profile_name in the main module."
  value       = aws_iam_instance_profile.ec2_client.name
}
