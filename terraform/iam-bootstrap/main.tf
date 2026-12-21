data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

locals {
  account_id   = data.aws_caller_identity.current.account_id
  region       = var.aws_region
  partition    = data.aws_partition.current.partition
  function_arn = "arn:${local.partition}:lambda:${local.region}:${local.account_id}:function:${var.name}"
  common_tags = merge(var.tags, {
    Application = "auto_judge"
    ManagedBy   = "terraform-iam-bootstrap"
  })
}

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "lambda" {
  name               = "${var.name}-execution"
  description        = "Lambda-only access to the auto_judge provider secret and KMS key"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
  tags               = local.common_tags
}

data "aws_iam_policy_document" "lambda" {
  statement {
    sid       = "ReadModelSecret"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = ["arn:${local.partition}:secretsmanager:${local.region}:${local.account_id}:secret:${var.secret_name}-*"]
  }

  statement {
    sid       = "DecryptModelSecret"
    actions   = ["kms:Decrypt", "kms:DescribeKey"]
    resources = ["arn:${local.partition}:kms:${local.region}:${local.account_id}:key/*"]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["secretsmanager.${local.region}.amazonaws.com"]
    }
  }

  statement {
    sid = "WriteFunctionLogs"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = ["arn:${local.partition}:logs:${local.region}:${local.account_id}:log-group:/aws/lambda/${var.name}:*"]
  }
}

resource "aws_iam_role_policy" "lambda" {
  name   = "${var.name}-execution"
  role   = aws_iam_role.lambda.id
  policy = data.aws_iam_policy_document.lambda.json
}

data "aws_iam_policy_document" "ec2_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "ec2_client" {
  name               = var.ec2_role_name
  description        = "Allows the auto_judge EC2 host to invoke only its model proxy"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
  tags               = local.common_tags
}

resource "aws_iam_instance_profile" "ec2_client" {
  name = var.ec2_role_name
  role = aws_iam_role.ec2_client.name
  tags = local.common_tags
}

data "aws_iam_policy_document" "ec2_client" {
  statement {
    sid       = "InvokeModelProxy"
    actions   = ["lambda:InvokeFunction"]
    resources = [local.function_arn]
  }
}

resource "aws_iam_role_policy" "ec2_client" {
  name   = "invoke-model-proxy"
  role   = aws_iam_role.ec2_client.id
  policy = data.aws_iam_policy_document.ec2_client.json
}
