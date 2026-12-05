from conductor.chaos import run_chaos


def test_chaos_covers_each_boundary(settings) -> None:  # type: ignore[no-untyped-def]
    lines = run_chaos(n=4, seed=1, cover=True, database_url=settings.database_url)
    assert len(lines) == 4
    points = [line.split()[1] for line in lines]
    assert points == ["model", "model-responded", "tool", "observation"]
    assert all(line.endswith(" ok") for line in lines)
