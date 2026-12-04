"""Unbiased pass@k.

Given n independent attempts and c successes, the unbiased estimator from
Chen et al. (the Codex paper) is:

    pass@k = 1 - comb(n - c, k) / comb(n, k)

It is the probability that a random subset of k attempts contains at least
one success. pass@1 is c / n. The estimator is only defined when n >= k.
"""

from __future__ import annotations

import math


def pass_at_k(n: int, c: int, k: int) -> float:
    if k < 1:
        raise ValueError("k must be >= 1")
    if n < k:
        raise ValueError(f"need at least k={k} attempts, got {n}")
    if c < 0 or c > n:
        raise ValueError(f"successes {c} is outside 0..{n}")
    if n - c < k:
        return 1.0
    return 1.0 - math.comb(n - c, k) / math.comb(n, k)
