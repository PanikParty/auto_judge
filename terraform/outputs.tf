output "lambda_function_name" {
  description = "Value for JUDGEBOT_CHAT_LAMBDA_FUNCTION and JUDGEBOT_JUDGE_LAMBDA_FUNCTION."
  value       = aws_lambda_function.proxy.function_name
}

output "lambda_function_arn" {
  description = "ARN of the model proxy Lambda."
  value       = aws_lambda_function.proxy.arn
}

output "aws_region" {
  description = "Region in which the proxy was deployed."
  value       = local.region
}

output "model_secret_arn" {
  description = "Secrets Manager ARN. The secret value is intentionally not in Terraform state."
  value       = aws_secretsmanager_secret.model.arn
}

output "model_secret_name" {
  description = "Populate/rotate this secret out-of-band with a JSON object containing api_key."
  value       = aws_secretsmanager_secret.model.name
}

output "kms_key_arn" {
  description = "KMS key protecting the model secret."
  value       = aws_kms_key.model_secret.arn
}

output "ec2_instance_profile_name" {
  description = "Instance profile to attach to the auto_judge EC2 host (null if create_ec2_role=false and no existing profile supplied)."
  value       = local.ec2_instance_profile_name != "" ? local.ec2_instance_profile_name : null
}

output "ec2_role_arn" {
  description = "IAM role the EC2 host uses to invoke the proxy."
  value       = var.create_ec2_role ? aws_iam_role.ec2_client[0].arn : (var.ec2_role_arn != "" ? var.ec2_role_arn : null)
}

output "env_template" {
  description = "Non-secret environment to install on the auto_judge host after updating the application."
  value       = <<-EOT
    JUDGEBOT_CHAT_PROVIDER=lambda
    JUDGEBOT_JUDGE_PROVIDER=lambda
    JUDGEBOT_CHAT_MODEL=${var.model_allowlist[0]}
    JUDGEBOT_JUDGE_MODEL=${var.model_allowlist[length(var.model_allowlist) - 1]}
    JUDGEBOT_CHAT_LAMBDA_FUNCTION=${aws_lambda_function.proxy.function_name}
    JUDGEBOT_JUDGE_LAMBDA_FUNCTION=${aws_lambda_function.proxy.function_name}
    JUDGEBOT_CHAT_LAMBDA_REGION=${local.region}
    JUDGEBOT_JUDGE_LAMBDA_REGION=${local.region}
    JUDGEBOT_CHAT_TIMEOUT=${var.lambda_timeout_seconds + 10}
    JUDGEBOT_JUDGE_TIMEOUT=${var.lambda_timeout_seconds + 10}
    JUDGEBOT_CHAT_LAMBDA_RETRIES=1
    JUDGEBOT_JUDGE_LAMBDA_RETRIES=1
    AWS_REGION=${local.region}
  EOT
}
