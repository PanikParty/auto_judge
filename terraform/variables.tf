variable "aws_region" {
  description = "AWS region for the Lambda proxy and its secret. Set explicitly for repeatable deployments."
  type        = string
  default     = "us-east-1"

  validation {
    condition     = can(regex("^[a-z]{2}(-gov)?-[a-z]+-[0-9]+$", var.aws_region))
    error_message = "aws_region must be a valid AWS region name, such as us-east-1."
  }
}

variable "name" {
  description = "Base name for the Lambda function and related resources."
  type        = string
  default     = "judgebot-model-proxy"

  validation {
    condition     = can(regex("^[a-zA-Z0-9-_]{1,48}$", var.name))
    error_message = "name must be 1-48 characters of letters, numbers, hyphens, or underscores."
  }
}

variable "secret_name" {
  description = "Secrets Manager secret name holding the provider API key as a JSON object with an api_key field. Terraform creates metadata only."
  type        = string
  default     = "judgebot/model-api-key"

  validation {
    condition     = can(regex("^[a-zA-Z0-9/_+=.@-]{1,512}$", var.secret_name))
    error_message = "secret_name contains characters not supported by Secrets Manager."
  }
}

variable "secret_recovery_window_days" {
  description = "Days a deleted secret can be recovered. Set to 0 only for disposable test environments."
  type        = number
  default     = 7

  validation {
    condition     = var.secret_recovery_window_days == 0 || (var.secret_recovery_window_days >= 7 && var.secret_recovery_window_days <= 30)
    error_message = "Recovery window must be 0 or between 7 and 30 days."
  }
}

variable "model_provider" {
  description = "Model provider API: 'anthropic' or 'kimi' (Moonshot AI OpenAI-compatible)."
  type        = string
  default     = "kimi"

  validation {
    condition     = contains(["anthropic", "kimi"], var.model_provider)
    error_message = "model_provider must be 'anthropic' or 'kimi'."
  }
}

variable "model_allowlist" {
  description = "Exact provider model names the proxy may invoke."
  type        = list(string)
  default     = ["kimi-k2.6", "kimi-k2.7-code", "kimi-k3", "kimi-k3.1-pro"]

  validation {
    condition     = length(var.model_allowlist) > 0 && alltrue([for m in var.model_allowlist : can(regex("^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$", m))])
    error_message = "model_allowlist must contain exact, valid model names."
  }
}

variable "lambda_execution_role_arn" {
  description = "Existing least-privilege Lambda execution role ARN. Required when create_lambda_role=false."
  type        = string
  default     = ""

  validation {
    condition     = var.lambda_execution_role_arn == "" || can(regex("^arn:[a-z0-9-]+:iam::[0-9]{12}:role/.+", var.lambda_execution_role_arn))
    error_message = "lambda_execution_role_arn must be empty or a valid IAM role ARN."
  }
}

variable "create_lambda_role" {
  description = "Create the Lambda execution role and its inline policy. Set false when roles are pre-provisioned by an IAM administrator."
  type        = bool
  default     = false
}

variable "create_ec2_role" {
  description = "Create an IAM role/instance profile for the auto_judge EC2 host, with permission to invoke only this proxy."
  type        = bool
  default     = true
}

variable "ec2_role_name" {
  description = "Name for the optional EC2 instance role and instance profile."
  type        = string
  default     = "judgebot-model-client"

  validation {
    condition     = can(regex("^[a-zA-Z0-9+=,.@_-]{1,64}$", var.ec2_role_name))
    error_message = "ec2_role_name is not a valid IAM role name."
  }
}

variable "ec2_instance_profile_name" {
  description = "Existing EC2 instance profile to use when create_ec2_role=false."
  type        = string
  default     = ""
}

variable "ec2_role_arn" {
  description = "Existing EC2 model-client role ARN to use when create_ec2_role=false."
  type        = string
  default     = ""

  validation {
    condition     = var.ec2_role_arn == "" || can(regex("^arn:[a-z0-9-]+:iam::[0-9]{12}:role/.+", var.ec2_role_arn))
    error_message = "ec2_role_arn must be empty or a valid IAM role ARN."
  }
}

variable "additional_caller_role_arns" {
  description = "Optional IAM role ARNs that may invoke the proxy. These roles still need lambda:InvokeFunction in their identity policies."
  type        = list(string)
  default     = []
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention for the Lambda function."
  type        = number
  default     = 14
}

variable "max_input_chars" {
  description = "Maximum combined system and message characters accepted by the proxy."
  type        = number
  default     = 200000

  validation {
    condition     = var.max_input_chars >= 1000 && var.max_input_chars <= 1000000
    error_message = "max_input_chars must be between 1000 and 1000000."
  }
}

variable "max_messages" {
  description = "Maximum message count accepted per model call."
  type        = number
  default     = 100

  validation {
    condition     = var.max_messages >= 1 && var.max_messages <= 500
    error_message = "max_messages must be between 1 and 500."
  }
}

variable "lambda_timeout_seconds" {
  description = "Lambda timeout. Must exceed one provider timeout plus any retry time."
  type        = number
  default     = 170

  validation {
    condition     = var.lambda_timeout_seconds >= 5 && var.lambda_timeout_seconds <= 300
    error_message = "lambda_timeout_seconds must be between 5 and 300."
  }
}

variable "provider_timeout_seconds" {
  description = "Maximum time the Lambda waits for each model-provider attempt."
  type        = number
  default     = 75

  validation {
    condition     = var.provider_timeout_seconds >= 2 && var.provider_timeout_seconds <= 120
    error_message = "provider_timeout_seconds must be between 2 and 120."
  }
}

variable "provider_retry_attempts" {
  description = "Total attempts for provider timeouts, rate limits, and transient 5xx responses."
  type        = number
  default     = 2

  validation {
    condition     = var.provider_retry_attempts >= 1 && var.provider_retry_attempts <= 3
    error_message = "provider_retry_attempts must be between 1 and 3."
  }
}

variable "secret_cache_ttl_seconds" {
  description = "How long a warm Lambda caches the provider key. Rotate the provider key only after allowing this cache to expire."
  type        = number
  default     = 300

  validation {
    condition     = var.secret_cache_ttl_seconds >= 0 && var.secret_cache_ttl_seconds <= 3600
    error_message = "secret_cache_ttl_seconds must be between 0 and 3600."
  }
}

variable "reserved_concurrency" {
  description = "Reserved concurrent executions, bounding spend if the caller is compromised. Null (default) uses unreserved account concurrency; set a value explicitly as a spend guardrail."
  type        = number
  default     = null
  nullable    = true

  validation {
    condition     = var.reserved_concurrency == null || (var.reserved_concurrency >= 1 && var.reserved_concurrency <= 1000)
    error_message = "reserved_concurrency must be null or between 1 and 1000."
  }
}

variable "tags" {
  description = "Tags applied to all taggable resources."
  type        = map(string)
  default     = {}
}
