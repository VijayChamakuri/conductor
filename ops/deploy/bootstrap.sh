#!/bin/bash
# One-time node setup, run by cloud-init (infra/terraform/user_data.sh.tftpl).
# Installs Docker, gVisor's runsc as a Docker runtime, and the AWS CLI;
# builds the sandbox image; and starts conductor.service. No secrets here.
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive
. /etc/os-release
arch="$(dpkg --print-architecture)"

install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
echo "deb [arch=${arch} signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" \
  > /etc/apt/sources.list.d/docker.list
curl -fsSL https://gvisor.dev/archive.key | gpg --dearmor --yes -o /usr/share/keyrings/gvisor-archive-keyring.gpg
echo "deb [arch=${arch} signed-by=/usr/share/keyrings/gvisor-archive-keyring.gpg] https://storage.googleapis.com/gvisor/releases release main" \
  > /etc/apt/sources.list.d/gvisor.list
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin runsc python3 unattended-upgrades

runsc install
systemctl restart docker
docker info --format '{{json .Runtimes}}' | grep -q runsc

snap install aws-cli --classic

install -d -m 0755 /srv/conductor/workspaces
docker build -t conductor-sandbox:local /opt/conductor/docker

install -m 0644 /opt/conductor/ops/deploy/conductor.service /etc/systemd/system/conductor.service
systemctl daemon-reload
systemctl enable --now conductor.service
