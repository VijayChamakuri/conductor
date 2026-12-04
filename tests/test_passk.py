import pytest

from conductor.eval.passk import pass_at_k


def test_pass_at_1_is_the_success_rate() -> None:
    assert pass_at_k(4, 1, 1) == 0.25
    assert pass_at_k(4, 4, 1) == 1.0
    assert pass_at_k(4, 0, 1) == 0.0


def test_pass_at_k_unbiased_estimator() -> None:
    # n=4, c=2, k=2: 1 - C(2, 2) / C(4, 2) = 1 - 1/6
    assert pass_at_k(4, 2, 2) == pytest.approx(1 - 1 / 6)
    # Not enough failures to fill a failing subset, so every draw of k succeeds.
    assert pass_at_k(3, 2, 2) == 1.0
    assert pass_at_k(3, 0, 2) == 0.0


def test_pass_at_k_rejects_too_few_attempts() -> None:
    with pytest.raises(ValueError):
        pass_at_k(1, 1, 3)
