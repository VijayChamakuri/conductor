#!/usr/bin/env bash
# M8b: export everything, download it, then destroy the deploy (ADR 0018).
# Never run in CI. Asks before destroying anything.
#
#   AWS_PROFILE=YOUR_PROFILE scripts/teardown.sh
set -euo pipefail
cd "$(dirname "$0")/.."

tf() { terraform -chdir=infra/terraform "$@"; }
ip="$(tf output -raw public_ip)"
bucket="$(tf output -raw bucket_name)"
ssh_key="${SSH_KEY:-$HOME/.ssh/conductor_aws}"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
out="results/m8b-${stamp}"
mkdir -p "$out"

echo "1/5 Export trajectories to s3://${bucket}/trajectories and write the deploy report on the node"
ssh -i "$ssh_key" "ubuntu@${ip}" "sudo docker exec conductor-worker-1 python -m conductor rl export \
  --output /srv/conductor/workspaces/export/episodes.parquet \
  --dest s3://${bucket}/trajectories \
  && sudo docker exec conductor-worker-1 python -m conductor deploy report \
  --output /srv/conductor/workspaces/export/deploy-report.json"

echo "2/5 Download them to ${out}"
aws s3 sync "s3://${bucket}/trajectories" "${out}/trajectories"
scp -i "$ssh_key" "ubuntu@${ip}:/srv/conductor/workspaces/export/deploy-report.json" "${out}/deploy-report.json"
ls -l "${out}" "${out}/trajectories"

read -r -p "Downloaded to ${out}. Destroy the node, the bucket, and every snapshot policy? Type destroy: " answer
if [ "$answer" != "destroy" ]; then
  echo "Nothing destroyed."
  exit 1
fi

echo "3/5 Allow the versioned bucket to be deleted"
tf apply -input=false -auto-approve -var force_destroy_bucket=true -target=aws_s3_bucket.trajectories
echo "4/5 terraform destroy"
tf destroy -input=false -var force_destroy_bucket=true

# Snapshots DLM already took outlive the policy and keep costing storage.
region="$(sed -n 's/^ *region *= *"\(.*\)"/\1/p' infra/terraform/terraform.tfvars)"
region="${region:-us-east-2}"
snapshots="$(aws ec2 describe-snapshots --region "$region" --owner-ids self \
  --filters Name=tag:Snapshot,Values=conductor-daily --query 'Snapshots[].SnapshotId' --output text)"
if [ -n "$snapshots" ]; then
  echo "5/5 Snapshots left by the daily policy: $snapshots"
  read -r -p "Delete them? Type delete: " answer
  if [ "$answer" = "delete" ]; then
    for id in $snapshots; do
      aws ec2 delete-snapshot --region "$region" --snapshot-id "$id"
    done
  fi
fi
echo "Done."
