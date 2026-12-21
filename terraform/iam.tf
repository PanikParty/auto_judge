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
  count = var.create_lambda_role ? 1 : 0

  name               = "${var.name}-execution"
  description        = "Lambda-only access to the auto_judge provider secret and KMS key"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
  tags               = local.common_tags
}

# Keep the KMS policy dependency acyclic while still scoping both the key and
# secret ARNs. This policy references the key and secret directly.
data "aws_iam_policy_document" "lambda" {
  statement {
    sid       = "ReadModelSecret"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.model.arn]
  }

  statement {
    sid       = "DecryptModelSecret"
    actions   = ["kms:Decrypt", "kms:DescribeKey"]
    resources = [aws_kms_key.model_secret.arn]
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
    resources = ["${aws_cloudwatch_log_group.proxy.arn}:*"]
  }
}

resource "aws_iam_role_policy" "lambda" {
  count = var.create_lambda_role ? 1 : 0

  name   = "${var.name}-execution"
  role   = aws_iam_role.lambda[0].id
  policy = data.aws_iam_policy_document.lambda.json
}

data "aws_iam_policy_document" "ec2_assume" {
  count = var.create_ec2_role ? 1 : 0

  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "ec2_client" {
  count = var.create_ec2_role ? 1 : 0

  name               = var.ec2_role_name
  description        = "Allows the auto_judge EC2 host to invoke only its model proxy"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume[0].json
  tags               = local.common_tags
}

resource "aws_iam_instance_profile" "ec2_client" {
  count = var.create_ec2_role ? 1 : 0

  name = var.ec2_role_name
  role = aws_iam_role.ec2_client[0].name
  tags = local.common_tags
}

data "aws_iam_policy_document" "ec2_client" {
  count = var.create_ec2_role ? 1 : 0

  statement {
    sid       = "InvokeModelProxy"
    actions   = ["lambda:InvokeFunction"]
    resources = [local.function_arn]
  }
}

resource "aws_iam_role_policy" "ec2_client" {
  count = var.create_ec2_role ? 1 : 0

  name   = "invoke-model-proxy"
  role   = aws_iam_role.ec2_client[0].id
  policy = data.aws_iam_policy_document.ec2_client[0].json
}
