variable "aws_region" {
  description = "AWS region for the Lambda proxy."
  type        = string
  default     = "us-east-1"
}

variable "name" {
  description = "Base name for the Lambda function and execution role."
  type        = string
  default     = "judgebot-model-proxy"
}

variable "secret_name" {
  description = "Secrets Manager secret name."
  type        = string
  default     = "judgebot/model-api-key"
}

variable "ec2_role_name" {
  description = "Name for the EC2 model-client role and instance profile."
  type        = string
  default     = "judgebot-model-client"
}

variable "tags" {
  description = "Tags applied to bootstrap resources."
  type        = map(string)
  default     = {}
}
