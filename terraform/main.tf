data "aws_caller_identity" "current" {}
data "aws_region" "current" {}
data "aws_partition" "current" {}

locals {
  account_id   = data.aws_caller_identity.current.account_id
  region       = data.aws_region.current.name
  partition    = data.aws_partition.current.partition
  function_arn = "arn:${local.partition}:lambda:${local.region}:${local.account_id}:function:${var.name}"
  common_tags = merge(var.tags, {
    Application = "auto_judge"
    ManagedBy   = "terraform"
  })
  lambda_execution_role_arn = var.create_lambda_role ? aws_iam_role.lambda[0].arn : var.lambda_execution_role_arn
  ec2_instance_profile_name = var.create_ec2_role ? aws_iam_instance_profile.ec2_client[0].name : var.ec2_instance_profile_name
  ec2_role_arn              = var.create_ec2_role ? aws_iam_role.ec2_client[0].arn : var.ec2_role_arn
  has_ec2_role              = local.ec2_role_arn != ""
}

# KMS key for the Secrets Manager secret. The key policy enables IAM delegation
# to this account; the Lambda execution identity policy grants least-privilege
# key usage after the role is created. Keeping the role ARN out of the key
# policy avoids a circular dependency when IAM is bootstrapped separately.
resource "aws_kms_key" "model_secret" {
  description             = "Encrypts ${var.secret_name} for the auto_judge model proxy"
  enable_key_rotation     = true
  deletion_window_in_days = 30
  tags                    = local.common_tags

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "EnableAccountIAMDelegation"
        Effect    = "Allow"
        Principal = { AWS = "arn:${local.partition}:iam::${local.account_id}:root" }
        Action    = "kms:*"
        Resource  = "*"
      }
    ]
  })
}

resource "aws_kms_alias" "model_secret" {
  name          = "alias/${replace(var.name, "/", "-")}-model-secret"
  target_key_id = aws_kms_key.model_secret.key_id
}

# Secret metadata only. Deliberately no aws_secretsmanager_secret_version:
# the API key is created/rotated out-of-band and never enters Terraform state.
resource "aws_secretsmanager_secret" "model" {
  name                    = var.secret_name
  description             = "Provider API key for the auto_judge Lambda model proxy"
  kms_key_id              = aws_kms_key.model_secret.arn
  recovery_window_in_days = var.secret_recovery_window_days
  tags                    = local.common_tags
}

# CloudWatch log group contains Lambda runtime logs, not provider request or
# response bodies. Retention limits operational data exposure.
resource "aws_cloudwatch_log_group" "proxy" {
  name              = "/aws/lambda/${var.name}"
  retention_in_days = var.log_retention_days
  tags              = local.common_tags
}

data "archive_file" "proxy" {
  type        = "zip"
  source_file = "${path.module}/lambda/proxy.py"
  output_path = "${path.module}/.build/proxy.zip"
}

resource "aws_lambda_function" "proxy" {
  function_name    = var.name
  description      = "Auto-judge model proxy; provider key remains in Secrets Manager"
  role             = local.lambda_execution_role_arn
  runtime          = "python3.12"
  handler          = "proxy.handler"
  filename         = data.archive_file.proxy.output_path
  source_code_hash = data.archive_file.proxy.output_base64sha256

  memory_size                    = 256
  timeout                        = var.lambda_timeout_seconds
  reserved_concurrent_executions = var.reserved_concurrency
  architectures                  = ["x86_64"]

  environment {
    variables = {
      MODEL_SECRET_ARN            = aws_secretsmanager_secret.model.arn
      SECRET_JSON_KEY             = "api_key"
      PROVIDER                    = var.model_provider
      KIMI_BASE_URL               = "https://api.moonshot.ai/v1"
      MODEL_ALLOWLIST             = jsonencode(var.model_allowlist)
      PROVIDER_TIMEOUT_SECONDS    = tostring(var.provider_timeout_seconds)
      PROVIDER_RETRY_ATTEMPTS     = tostring(var.provider_retry_attempts)
      SECRET_CACHE_TTL_SECONDS    = tostring(var.secret_cache_ttl_seconds)
      MAX_INPUT_CHARS             = tostring(var.max_input_chars)
      MAX_MESSAGES                = tostring(var.max_messages)
      AWS_CONNECT_TIMEOUT_SECONDS = "2"
      AWS_READ_TIMEOUT_SECONDS    = "5"
      LOG_LEVEL                   = "INFO"
    }
  }

  tags = local.common_tags

  depends_on = [aws_cloudwatch_log_group.proxy]

  lifecycle {
    precondition {
      condition     = var.lambda_timeout_seconds >= (var.provider_timeout_seconds * var.provider_retry_attempts) + 5
      error_message = "lambda_timeout_seconds must cover all provider attempts plus five seconds."
    }
  }
}

resource "aws_lambda_permission" "ec2_client" {
  count = local.has_ec2_role ? 1 : 0

  statement_id  = "AllowJudgebotEC2Invoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.proxy.function_name
  principal     = local.ec2_role_arn
}

resource "aws_lambda_permission" "additional_callers" {
  for_each = toset(var.additional_caller_role_arns)

  statement_id  = "AllowCaller${substr(sha256(each.value), 0, 12)}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.proxy.function_name
  principal     = each.value
}
