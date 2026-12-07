"""Print the cost ESTIMATE of the M8b node (ADR 0018, docs/deploy.md).

    python3 scripts/deploy_cost.py [--tfvars infra/terraform/terraform.tfvars]

An estimate from on-demand list prices, not a measurement and not a bill.
Check them against the AWS pricing pages for the region before applying.
A month is 730 hours, as AWS prices monthly rates. Snapshot storage is
bounded by one full copy of the root volume: EBS snapshots are incremental,
so the real figure is lower. S3, data transfer, and SSM are not included.
"""

from __future__ import annotations

import argparse
import re
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

# us-east-2 on-demand list prices used for the estimate (USD).
T3_LARGE_PER_HOUR = Decimal("0.0832")
GP3_PER_GB_MONTH = Decimal("0.08")
PUBLIC_IPV4_PER_HOUR = Decimal("0.005")
SNAPSHOT_PER_GB_MONTH = Decimal("0.05")
HOURS_PER_MONTH = Decimal(730)

DEFAULTS = {"instance_type": "t3.large", "root_volume_gb": "40", "live_window_days": "14"}


def read_tfvars(path: Path) -> dict[str, str]:
    values = dict(DEFAULTS)
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            match = re.match(r'\s*(\w+)\s*=\s*"?([^"#]+?)"?\s*(#.*)?$', line)
            if match and match.group(1) in values:
                values[match.group(1)] = match.group(2).strip()
    return values


def cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def estimate(instance_type: str, root_gb: int, days: int) -> list[tuple[str, str, Decimal]]:
    if instance_type != "t3.large":
        raise SystemExit(
            f"no list price recorded for {instance_type}; the estimate covers t3.large"
        )
    hours = Decimal(days * 24)
    months = hours / HOURS_PER_MONTH
    return [
        ("EC2 t3.large", f"{T3_LARGE_PER_HOUR} USD/h x {hours} h", T3_LARGE_PER_HOUR * hours),
        (
            f"EBS gp3 {root_gb} GB",
            f"{GP3_PER_GB_MONTH} USD/GB-month x {root_gb} GB x {hours}/730 months",
            GP3_PER_GB_MONTH * root_gb * months,
        ),
        ("Public IPv4", f"{PUBLIC_IPV4_PER_HOUR} USD/h x {hours} h", PUBLIC_IPV4_PER_HOUR * hours),
        (
            f"Snapshots, at most {root_gb} GB",
            f"{SNAPSHOT_PER_GB_MONTH} USD/GB-month x {root_gb} GB x {hours}/730 months",
            SNAPSHOT_PER_GB_MONTH * root_gb * months,
        ),
    ]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tfvars", type=Path, default=Path("infra/terraform/terraform.tfvars"))
    args = parser.parse_args()
    values = read_tfvars(args.tfvars)
    days = int(values["live_window_days"])
    rows = estimate(values["instance_type"], int(values["root_volume_gb"]), days)
    print(f"ESTIMATE for {days} days (list prices, not a bill):")
    for name, arithmetic, amount in rows:
        print(f"  {name:<28} {arithmetic:<52} {cents(amount):>7} USD")
    total = sum((amount for _, _, amount in rows), Decimal(0))
    print(f"  {'Total':<28} {'':<52} {cents(total):>7} USD")
    print(
        "Not included: S3, data transfer, SSM, and model API spend "
        "(capped by CONDUCTOR_DAILY_SPEND_CAP_USD)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
