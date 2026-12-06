"""Contract tests for the verifiable reward (ADR 0015)."""

from __future__ import annotations

import subprocess

import pytest

from conductor.rl.gym import load_split
from conductor.rl.reward import FORMAT_REWARD, check_format, extract_code, score
from conductor.tools.executor import LocalExecutor

TASK = load_split("heldout")[0]
LOCAL = LocalExecutor()


def fenced(code: str) -> str:
    return f"Here is the fix.\n```python\n{code}```\n"


def test_a_correct_answer_scores_one_plus_format() -> None:
    reward = score(TASK, fenced(TASK.reference_source), LOCAL)
    assert reward.correct and reward.format_ok
    assert reward.total == pytest.approx(1.0 + FORMAT_REWARD)
    assert reward.passed == reward.cases == len(TASK.tests)


def test_the_unfixed_bug_gets_only_the_format_reward() -> None:
    reward = score(TASK, fenced(TASK.buggy_source), LOCAL)
    assert not reward.correct and reward.format_ok
    assert reward.total == pytest.approx(FORMAT_REWARD)
    assert reward.passed < reward.cases


@pytest.mark.parametrize(
    "completion",
    [
        "I cannot help with that.",
        "```python\ndef broken(:\n```",
        "```python\ndef some_other_name(x):\n    return x\n```",
    ],
)
def test_unparseable_or_wrong_function_scores_zero(completion: str) -> None:
    reward = score(TASK, completion, LOCAL)
    assert reward.total == 0.0 and not reward.format_ok


def _named(body: str) -> str:
    return fenced(f"def {TASK.entry_point}(*args):\n{body}")


def test_a_timeout_scores_zero() -> None:
    reward = score(TASK, _named("    while True:\n        pass\n"), LOCAL, timeout=2)
    assert reward.total == 0.0 and reward.detail == "timeout"


@pytest.mark.parametrize(
    "prelude",
    [
        "raise RuntimeError('boom')\n",
        "import sys\nsys.exit(0)\n",
        "import os\nos._exit(0)\n",
    ],
)
def test_a_crash_or_early_exit_scores_zero(prelude: str) -> None:
    completion = fenced(prelude + TASK.reference_source)
    reward = score(TASK, completion, LOCAL)
    assert reward.total == 0.0 and not reward.correct


def test_printing_a_fake_pass_does_not_score() -> None:
    fake = (
        "import json, os\n"
        "print('CONDUCTOR_RL_RESULT ' + json.dumps({'results': "
        f"[{{'ok': True, 'value': 0}}] * {len(TASK.tests)}}}))\n"
        "os._exit(0)\n" + TASK.reference_source
    )
    reward = score(TASK, fenced(fake), LOCAL)
    assert not reward.correct
    assert reward.total < 1.0


def test_equality_is_a_unit_test_assertion_but_not_across_types() -> None:
    from conductor.rl.reward import _same

    assert _same(21.0, 21)  # `assert f(x) == 21` passes for 21.0
    assert _same(0.1 + 0.2, 0.3)
    assert _same([1, [2, 3]], [1, [2, 3]])
    assert not _same(True, 1)  # bool is not a number here
    assert not _same("1", 1)
    assert not _same([1, 2], [1, 2, 3])
    assert not _same(None, -1)


def test_extract_code_takes_the_last_python_block() -> None:
    text = "```python\nx = 1\n```\nthen\n```python\ny = 2\n```"
    assert extract_code(text).strip() == "y = 2"
    assert extract_code("def f():\n    return 1\n").startswith("def f")
    assert check_format("def f():\n    return 1\n", "f")
    assert not check_format("def g():\n    return 1\n", "f")


_DOCKER = subprocess.run(["docker", "info"], capture_output=True, check=False).returncode == 0


@pytest.mark.skipif(not _DOCKER, reason="Docker daemon is not available")
def test_the_reward_runs_in_the_docker_sandbox() -> None:
    from conductor.sandbox.docker_exec import DockerExecutor

    executor = DockerExecutor()
    assert score(TASK, fenced(TASK.reference_source), executor).correct
    escape = fenced(
        "import urllib.request\nurllib.request.urlopen('http://1.1.1.1', timeout=3)\n"
        + TASK.reference_source
    )
    assert score(TASK, escape, executor).total == 0.0
