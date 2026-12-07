#!/usr/bin/env bash
# M8b: create the single-node deploy on AWS (ADR 0018, docs/deploy.md).
# THIS COSTS MONEY. Never run in CI. Needs terraform, the AWS CLI with a
# profile for the target account, infra/terraform/terraform.tfvars, and the
# SSM parameters under /conductor/ (docs/deploy.md lists them).
#
#   AWS_PROFILE=YOUR_PROFILE scripts/deploy.sh
set -euo pipefail
cd "$(dirname "$0")/.."

for tool in terraform aws python3; do
  command -v "$tool" >/dev/null || { echo "$tool is not installed" >&2; exit 1; }
done
if [ ! -f infra/terraform/terraform.tfvars ]; then
  echo "copy infra/terraform/terraform.tfvars.example to infra/terraform/terraform.tfvars and fill it in" >&2
  exit 1
fi
region="$(sed -n 's/^ *region *= *"\(.*\)"/\1/p' infra/terraform/terraform.tfvars)"
region="${region:-us-east-2}"

echo "AWS account: $(aws sts get-caller-identity --query Account --output text)  region: ${region}"
# Read-only check: the required secrets exist before anything is created.
missing=$(aws ssm get-parameters --region "$region" \
  --names /conductor/api-token /conductor/postgres-password /conductor/anthropic-api-key \
  --query 'InvalidParameters' --output text)
if [ -n "$missing" ] && [ "$missing" != "None" ]; then
  echo "missing SSM parameters: $missing (see docs/deploy.md)" >&2
  exit 1
fi

python3 scripts/deploy_cost.py --tfvars infra/terraform/terraform.tfvars

cd infra/terraform
terraform init -input=false
terraform plan -input=false -out=tfplan
read -r -p "Apply this plan? It creates billable AWS resources. Type yes to continue: " answer
if [ "$answer" != "yes" ]; then
  echo "Not applied."
  exit 1
fi
terraform apply -input=false tfplan
rm -f tfplan
terraform output
echo "Bootstrap takes several minutes. Follow it with: ssh ubuntu@IP sudo tail -f /var/log/conductor-bootstrap.log"
