"""Static checks on the deploy configuration (ADR 0018). No AWS call, no credentials.

The Terraform checks read the .tf source. CI also runs `terraform fmt -check`,
`init -backend=false`, and `validate` in the `terraform` job.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
TF = ROOT / "infra" / "terraform"


def _tf() -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted(TF.glob("*.tf")))


def _blocks(source: str, kind: str, type_: str) -> dict[str, str]:
    """Body of each `resource "TYPE" "NAME" { ... }`, by NAME (brace-matched)."""

    found: dict[str, str] = {}
    for match in re.finditer(rf'{kind} "{re.escape(type_)}" "([^"]+)" \{{', source):
        depth, index = 1, match.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(source[index], 0)
            index += 1
        found[match.group(1)] = source[match.end() : index - 1]
    return found


def test_instance_uses_standard_credits_imdsv2_and_an_encrypted_gp3_root() -> None:
    (node,) = _blocks(_tf(), "resource", "aws_instance").values()
    assert re.search(r'cpu_credits\s*=\s*"standard"', node)
    assert re.search(r'http_tokens\s*=\s*"required"', node)
    root = node[node.index("root_block_device") :]
    assert re.search(r"encrypted\s*=\s*true", root)
    assert re.search(r'volume_type\s*=\s*"gp3"', root)
    assert re.search(r"data\.aws_ami\.ubuntu\.id", node)


def test_port_22_is_open_only_to_ssh_cidr() -> None:
    source = _tf()
    rules = _blocks(source, "resource", "aws_vpc_security_group_ingress_rule")
    assert rules, "no ingress rules found"
    for name, body in rules.items():
        low = int(re.search(r"from_port\s*=\s*(\d+)", body).group(1))  # type: ignore[union-attr]
        high = int(re.search(r"to_port\s*=\s*(\d+)", body).group(1))  # type: ignore[union-attr]
        cidr = re.search(r"cidr_ipv4\s*=\s*(\S+)", body).group(1)  # type: ignore[union-attr]
        if low <= 22 <= high:
            assert cidr == "var.ssh_cidr", name
        else:
            assert (low, high) in {(80, 80), (443, 443)}, name
    assert "cidr_ipv6" not in source
    assert "aws_security_group_rule" not in source  # rules only as the resources checked above
    variables = (TF / "variables.tf").read_text(encoding="utf-8")
    ssh = variables[variables.index('variable "ssh_cidr"') :]
    ssh = ssh[: ssh.index('\nvariable "')]
    assert not re.search(r"^\s*default\s*=", ssh, re.M)
    assert 'split("/", var.ssh_cidr)[1]) > 0' in ssh


def test_trajectory_bucket_is_private_encrypted_versioned_and_expiring() -> None:
    source = _tf()
    (block,) = _blocks(source, "resource", "aws_s3_bucket_public_access_block").values()
    for setting in (
        "block_public_acls",
        "block_public_policy",
        "ignore_public_acls",
        "restrict_public_buckets",
    ):
        assert re.search(rf"{setting}\s*=\s*true", block), setting
    (sse,) = _blocks(
        source, "resource", "aws_s3_bucket_server_side_encryption_configuration"
    ).values()
    assert "sse_algorithm" in sse
    (versioning,) = _blocks(source, "resource", "aws_s3_bucket_versioning").values()
    assert '"Enabled"' in versioning
    (lifecycle,) = _blocks(source, "resource", "aws_s3_bucket_lifecycle_configuration").values()
    assert "noncurrent_version_expiration" in lifecycle


def test_budget_alerts_at_20_50_80_usd_by_email() -> None:
    source = _tf()
    (budget,) = _blocks(source, "resource", "aws_budgets_budget").values()
    assert "subscriber_email_addresses = [var.budget_email]" in budget
    assert '"ABSOLUTE_VALUE"' in budget
    assert "include_credit = false" in budget
    assert re.search(r"default\s*=\s*\[20, 50, 80\]", (TF / "variables.tf").read_text())


def test_instance_role_is_limited_to_the_bucket_and_conductor_parameters() -> None:
    iam = (TF / "iam.tf").read_text(encoding="utf-8")
    actions = set()
    for listed in re.findall(r"actions\s*=\s*\[([^\]]*)\]", iam):
        actions.update(re.findall(r'"([a-z0-9]+:[A-Za-z]+)"', listed))
    actions.discard("sts:AssumeRole")
    assert actions == {
        "s3:ListBucket",
        "s3:GetObject",
        "s3:PutObject",
        "ssm:GetParameter",
        "ssm:GetParameters",
        "ssm:GetParametersByPath",
        "kms:Decrypt",
    }
    assert "parameter/conductor/*" in iam
    assert '"*"' not in iam  # no wildcard resource


def test_single_node_no_lb_no_nat_daily_snapshots_local_state() -> None:
    source = _tf()
    for forbidden in ("aws_lb", "aws_alb", "aws_elb", "aws_nat_gateway", "aws_ecs_", 'backend "'):
        assert forbidden not in source, forbidden
    (dlm,) = _blocks(source, "resource", "aws_dlm_lifecycle_policy").values()
    assert re.search(r"count\s*=\s*7", dlm)
    assert re.search(r"interval\s*=\s*24", dlm)
    assert re.search(r'version\s*=\s*"= \d+\.\d+\.\d+"', source)  # exact provider pin
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for pattern in ("*.tfstate", "*.tfstate.*", "*.tfvars", ".terraform/"):
        assert pattern in ignored, pattern
    example = (TF / "terraform.tfvars.example").read_text(encoding="utf-8")
    assert "YOUR_PUBLIC_IP/32" in example and "<" not in example


def test_user_data_holds_no_secret() -> None:
    template = (TF / "user_data.sh.tftpl").read_text(encoding="utf-8")
    assert not re.search(
        r"(?i)(api[_-]?key|password|private[_-]?key|webhook[_-]?secret)\s*=", template
    )


def _compose() -> dict[str, Any]:
    class Loader(yaml.SafeLoader):
        pass

    # Compose's `!reset` tag: the overlay clears a list from the base file.
    Loader.add_constructor("!reset", lambda loader, node: [])
    return yaml.load((ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8"), Loader=Loader)


def test_only_caddy_publishes_ports() -> None:
    services = _compose()["services"]
    published = {name for name, spec in services.items() if spec.get("ports")}
    assert published == {"caddy"}
    assert services["caddy"]["ports"] == ["80:80", "443:443"]
    for name in ("postgres", "api", "otel-collector", "grafana"):
        assert services[name]["ports"] == [], name


@pytest.mark.parametrize(
    "route", ["/github/webhook", "/playground/api/*", "/leaderboard*", "/playground*"]
)
def test_caddy_routes(route: str) -> None:
    caddyfile = (ROOT / "ops" / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    assert f"handle {route} {{" in caddyfile


def _secrets_module() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "deploy_secrets", ROOT / "ops" / "deploy" / "secrets.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _parameters(path: Path, values: dict[str, str]) -> Path:
    import json

    source = path / "parameters.json"
    source.write_text(
        json.dumps(
            {"Parameters": [{"Name": f"/conductor/{k}", "Value": v} for k, v in values.items()]}
        )
    )
    return source


def test_start_writes_ssm_secrets_to_files_and_requires_the_core_ones(tmp_path: Path) -> None:
    secrets = _secrets_module()
    required = {"api-token": "T", "postgres-password": "P", "anthropic-api-key": "K"}
    assert secrets.main(_parameters(tmp_path, {"api-token": "T"}), tmp_path) == 1
    pem = "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n"
    values = {**required, "github-app-private-key": pem, "github-webhook-secret": "W"}
    assert secrets.main(_parameters(tmp_path, values), tmp_path) == 0
    env = (tmp_path / "secrets.env").read_text()
    assert "CONDUCTOR_API_TOKEN='T'" in env and "CONDUCTOR_GITHUB_WEBHOOK_SECRET='W'" in env
    assert "CONDUCTOR_GITHUB_OAUTH_CLIENT_SECRET=''" in env
    assert (tmp_path / "github-app.pem").read_text() == pem
    assert (tmp_path / "secrets.env").stat().st_mode & 0o777 == 0o600
    multiline = {**required, "api-token": "a\nb"}
    assert secrets.main(_parameters(tmp_path, multiline), tmp_path) == 1


def test_cost_estimate_in_the_runbook_matches_the_script() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "deploy_cost", ROOT / "scripts" / "deploy_cost.py"
    )
    assert spec is not None and spec.loader is not None
    cost = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cost)
    rows = cost.estimate("t3.large", 40, 14)
    runbook = (ROOT / "docs" / "deploy.md").read_text(encoding="utf-8")
    for name, _, amount in rows:
        assert f"| {name} |" in runbook, name
        assert f"| {cost.cents(amount)} |" in runbook, name
    total = cost.cents(sum(amount for _, _, amount in rows))
    assert f"| **Total (estimate)** | | | **{total}** |" in runbook
    assert "estimate" in runbook.lower()
