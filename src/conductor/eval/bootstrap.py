"""Paired bootstrap confidence intervals for an eval comparison.

Tasks are paired by id. Each resample draws task indexes with replacement
and recomputes the mean of (current - baseline). The 95% interval is the
2.5 and 97.5 percentiles of those means. A pass-rate regression is
significant when the whole interval is below zero. A cost regression is
significant when the whole interval is above zero.

The default gate still fails on any previously passing task that drops.
`--significance` uses this interval instead, so a one-task dip in a large
suite does not block a pull request unless the interval excludes zero.
"""

from __future__ import annotations

import random
from dataclasses import dataclass


@dataclass(frozen=True)
class Interval:
    mean: float
    low: float
    high: float

    @property
    def significant_decrease(self) -> bool:
        return self.high < 0

    @property
    def significant_increase(self) -> bool:
        return self.low > 0


def paired_bootstrap(
    baseline: list[float],
    current: list[float],
    *,
    samples: int = 2000,
    seed: int = 0,
) -> Interval:
    if len(baseline) != len(current) or not baseline:
        raise ValueError("paired bootstrap needs the same non-empty lists")
    if samples < 100:
        raise ValueError("samples must be >= 100")
    width = len(baseline)
    point = sum(current[i] - baseline[i] for i in range(width)) / width
    rng = random.Random(seed)
    diffs: list[float] = []
    for _ in range(samples):
        total = 0.0
        for _draw in range(width):
            index = rng.randrange(width)
            total += current[index] - baseline[index]
        diffs.append(total / width)
    diffs.sort()
    return Interval(mean=point, low=_quantile(diffs, 0.025), high=_quantile(diffs, 0.975))


def _quantile(sorted_values: list[float], p: float) -> float:
    if not sorted_values:
        raise ValueError("empty sample")
    position = (len(sorted_values) - 1) * p
    low = int(position)
    high = min(low + 1, len(sorted_values) - 1)
    weight = position - low
    return sorted_values[low] * (1 - weight) + sorted_values[high] * weight
