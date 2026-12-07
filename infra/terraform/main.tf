# One EC2 node in the default VPC running the docker compose stack (ADR 0018).
# No load balancer and no NAT gateway: Caddy on the node terminates TLS, and
# the node has a public Elastic IP.

data "aws_vpc" "default" {
  default = true
}

data "aws_subnets" "default" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }

  filter {
    name   = "default-for-az"
    values = ["true"]
  }
}

data "aws_ami" "ubuntu" {
  most_recent = true
  owners      = ["099720109477"] # Canonical

  filter {
    name   = "name"
    values = ["ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*"]
  }

  filter {
    name   = "virtualization-type"
    values = ["hvm"]
  }
}

locals {
  public_ip    = aws_eip.node.public_ip
  site_address = var.domain != "" ? var.domain : "${replace(aws_eip.node.public_ip, ".", "-")}.sslip.io"
}

resource "aws_key_pair" "operator" {
  key_name   = "${var.name}-operator"
  public_key = var.ssh_public_key
}

resource "aws_security_group" "node" {
  name        = "${var.name}-node"
  description = "HTTP and HTTPS from anywhere, SSH from one CIDR"
  vpc_id      = data.aws_vpc.default.id
}

resource "aws_vpc_security_group_ingress_rule" "http" {
  security_group_id = aws_security_group.node.id
  description       = "HTTP (ACME challenges and redirect to HTTPS)"
  ip_protocol       = "tcp"
  from_port         = 80
  to_port           = 80
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_vpc_security_group_ingress_rule" "https" {
  security_group_id = aws_security_group.node.id
  description       = "HTTPS"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_vpc_security_group_ingress_rule" "ssh" {
  security_group_id = aws_security_group.node.id
  description       = "SSH from the operator only"
  ip_protocol       = "tcp"
  from_port         = 22
  to_port           = 22
  cidr_ipv4         = var.ssh_cidr
}

resource "aws_vpc_security_group_egress_rule" "all" {
  security_group_id = aws_security_group.node.id
  description       = "Model APIs, GitHub, package mirrors, ACME"
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}

# Allocated before the instance so its address can go into user data.
resource "aws_eip" "node" {
  domain = "vpc"

  tags = {
    Name = "${var.name}-node"
  }
}

resource "aws_instance" "node" {
  ami                    = data.aws_ami.ubuntu.id
  instance_type          = var.instance_type
  subnet_id              = sort(data.aws_subnets.default.ids)[0]
  vpc_security_group_ids = [aws_security_group.node.id]
  key_name               = aws_key_pair.operator.key_name
  iam_instance_profile   = aws_iam_instance_profile.node.name
  monitoring             = false

  # Standard credits: a burstable instance that runs out of credits slows
  # down instead of billing for surplus credits.
  credit_specification {
    cpu_credits = "standard"
  }

  # IMDSv2 only. Hop limit 2 lets the worker container reach the instance
  # role (for the S3 export) through Docker's bridge.
  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 2
  }

  root_block_device {
    volume_type           = "gp3"
    volume_size           = var.root_volume_gb
    encrypted             = true
    delete_on_termination = true

    tags = {
      Name     = "${var.name}-root"
      Snapshot = "${var.name}-daily"
    }
  }

  # Configuration only. Secrets are read from SSM Parameter Store at start
  # (ops/deploy/start.sh) and never appear here.
  user_data = templatefile("${path.module}/user_data.sh.tftpl", {
    repo_url               = var.repo_url
    git_ref                = var.git_ref
    region                 = var.region
    site_address           = local.site_address
    github_app_id          = var.github_app_id
    github_repos           = join(",", var.github_repos)
    github_dry_run         = var.github_dry_run ? "1" : "0"
    playground_auth        = var.playground_auth
    github_oauth_client_id = var.github_oauth_client_id
    daily_spend_cap_usd    = var.daily_spend_cap_usd
    trajectory_bucket      = aws_s3_bucket.trajectories.bucket
  })
  user_data_replace_on_change = true

  tags = {
    Name       = "${var.name}-node"
    LiveWindow = "${var.live_window_days}d"
  }
}

resource "aws_eip_association" "node" {
  instance_id   = aws_instance.node.id
  allocation_id = aws_eip.node.id
}
