# auto_judge AWS model-key broker

Terraform for the repeatably deployable model-access boundary discussed in
issue review. The auto_judge host calls this Lambda with IAM-authenticated
`lambda:InvokeFunction`; the Lambda is the only workload allowed to read the
provider secret and its KMS key.

This is intentionally a small, single-account/single-region module. It does
not manage the existing EC2 instance, CloudFront distribution, application
installation, DNS, or the model provider account.

## Security properties

- The provider key is a Secrets Manager secret encrypted with a dedicated
  customer-managed KMS key with automatic key rotation.
- **No `aws_secretsmanager_secret_version` resource exists.** Terraform state
  contains no provider API key. The secret is created/rotated out-of-band.
- The EC2 role gets only `lambda:InvokeFunction` on the function ARN. It gets
  no `kms:Decrypt`, no `secretsmanager:GetSecretValue`, and no permission to
  read Lambda environment variables or the Lambda execution role.
- The Lambda execution role can read exactly one secret and use exactly one
  KMS key, constrained to the Secrets Manager service.
- The Lambda resource policy allows invocation only from the EC2 role and
  explicitly listed additional caller roles. The Lambda has no Function URL
  and is not exposed to the internet.
- The proxy has an exact model allowlist, request-size/token limits, a provider
  timeout, bounded concurrency, and sanitized responses/logs.
- Lambda is not a spend boundary against a compromised EC2 host. The host can
  still invoke the allowed models. Use provider-side quotas and Lambda
  concurrency/CloudWatch alarms as additional controls.

## Requirements

- Terraform >= 1.5
- AWS credentials for the target account, with permission to manage KMS,
  Secrets Manager metadata, Lambda, IAM roles/policies, and CloudWatch Logs.
- An existing Anthropic or Kimi (Moonshot AI) API key, held outside
  Terraform.

The module uses the AWS provider with an explicit `aws_region` variable. The
region is deliberately not left to ambient shell configuration.

## 1. Initialize and validate

```sh
cd terraform
cp terraform.tfvars.example terraform.tfvars
# edit terraform.tfvars: region, names, model allowlist, tags
terraform init
terraform fmt -check -recursive
terraform validate
terraform plan -out=tfplan
```

`terraform.tfvars`, state, plan files, and `.terraform/` are gitignored.
Review the plan for the expected KMS key, secret, Lambda, IAM roles/policies,
and log group. **There must be no secret-version resource and no API key in
the plan.**

## 2. Bootstrap the provider key outside Terraform

After `terraform apply`, read the secret name from Terraform output:

```sh
SECRET_NAME="$(terraform output -raw model_secret_name)"
REGION="$(terraform output -raw aws_region)"
```

Read the key from a local file with restrictive permissions (the example uses
an environment variable only to pass it to the AWS CLI; do not write it into
shell history or this repository):

```sh
install -m 600 /dev/null ./provider-key.txt
# Put the raw Anthropic or Kimi API key into provider-key.txt with an editor.
KEY="$(tr -d '\r\n' < ./provider-key.txt)"
export KEY
SECRET_JSON="$(python3 -c 'import json, os; print(json.dumps({"api_key": os.environ["KEY"]}))')"
aws secretsmanager put-secret-value \
  --region "$REGION" \
  --secret-id "$SECRET_NAME" \
  --secret-string "$SECRET_JSON"
unset KEY SECRET_JSON
shred -u ./provider-key.txt 2>/dev/null || rm -f ./provider-key.txt
```

On environments where the AWS CLI command and environment are logged, prefer
an interactive wrapper that creates the JSON on stdin rather than exporting a
key in the environment. The essential boundary is that no key is represented
in Terraform input or state.

## 3. Apply the infrastructure

```sh
terraform apply tfplan
terraform output -json
```

Apply creates the infrastructure before the key is populated. Lambda invocations
fail closed until the secret exists.

## 4. Attach the EC2 role and configure auto_judge

Use the instance-profile output to attach the role to the existing auto_judge
EC2 instance:

```sh
aws ec2 associate-iam-instance-profile \
  --region "$REGION" \
  --instance-id i-0006454280bd7dbc4 \
  --iam-instance-profile Name="$(terraform output -raw ec2_instance_profile_name)"
```

If the instance already has an instance profile, replace it instead of trying
to attach a second one. The application needs no static AWS access key:
`judgebot.lambda_backend` uses IMDSv2 to obtain temporary role credentials.

The environment template is:

```sh
terraform output -raw env_template
```

Install those values into the service environment after deploying an
auto_judge version that includes `JUDGEBOT_*_PROVIDER=lambda`. The two model
variables default to the first and last allowlisted models; set them
explicitly for a stronger judge than chatbot if desired.

## 5. Verify

```sh
# Application tests (including a real loopback HTTP transport test).
python -m pytest -q

# Lambda handler tests.
cd terraform
python -m unittest discover -s tests -v
terraform validate
```

For an AWS-level test, use the AWS CLI with the EC2 role (or a role explicitly
in `additional_caller_role_arns`) to invoke the function with a small
allowlisted request. Do not invoke with an administrator credential and treat
that as proof the EC2 role works. Verify:

1. EC2 can invoke the function.
2. An unrelated role without the resource-policy grant is denied.
3. The EC2 role cannot call `secretsmanager:GetSecretValue` or `kms:Decrypt`.
4. CloudWatch logs contain neither provider keys nor model response bodies.

Then call auto_judge and inspect its `llm` span to confirm a real model name
and token counts.

## Rotation

Provider keys are not KMS-managed plaintext. Rotation is two separate actions:

1. Rotate/revoke the key at the model provider.
2. `aws secretsmanager put-secret-value` with the new key. Keep the old provider
   key valid until the Lambda secret and cache have switched, then revoke the
   old provider key.

The Lambda caches the secret for `secret_cache_ttl_seconds` (default 300).
Warm execution environments pick up the new secret after that TTL. To force
immediate refresh, publish a new Lambda version / update the function
configuration after the secret update. KMS key rotation is automatic and does
not change the provider API key.

## Terraform state and secret exposure

State still contains the secret ARN/name, KMS key ARN/policy, Lambda
configuration, IAM roles, and other metadata. Protect state as sensitive and
restrict access. It does not contain the provider key when this module is used
as written. If you add `aws_secretsmanager_secret_version`, an `aws_ssm_parameter`
value, or an `aws_lambda_function` environment variable containing the key,
the key will be written to state and the security boundary is weakened.

## Existing resources and adoption

This module creates the Lambda boundary rather than importing the existing
EC2 deployment. The current production EC2 instance id and CloudFront resource
ids are intentionally kept in deployment notes, not hard-coded into the
reusable module. For a fresh environment, add an EC2 module that references
the `ec2_instance_profile_name` output and configures auto_judge with the
`env_template` output.
