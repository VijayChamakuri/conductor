"""The task gym: seeded single-file Python code-fix tasks (ADR 0015).

Each task is one small function with a documented intent and one planted
bug. The model sees the buggy function and the instruction; it never sees
the hidden tests. A hidden test is a list of call arguments and the
expected return value, computed by running the reference implementation at
generation time (trusted code, never the model's).

Families are templates with parameters (names, constants, thresholds).
`generate(seed)` draws a fixed number of distinct (family, parameters)
tasks, checks that every reference passes and every bug fails at least one
hidden test, and splits them into train and held-out. The split is
committed as JSONL under evals/rl/, and `tests/test_rl_gym.py` fails if
regenerating from the pinned seed disagrees with the committed files, or if
a held-out task can reach training.
"""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

GYM_SEED = 7
TRAIN_SIZE = 200
HELDOUT_SIZE = 50
SPLITS = ("train", "heldout")
GYM_DIR = Path(__file__).resolve().parents[3] / "evals" / "rl"

PROMPT = (
    "The Python function below has one bug. Fix it so the function does what its docstring "
    "says. Reply with the complete corrected function in a single ```python code block and "
    "nothing else.\n\n```python\n{source}```\n"
)


@dataclass(frozen=True)
class Task:
    id: str
    split: str
    family: str
    entry_point: str
    prompt: str
    buggy_source: str
    # Trusted. Used to compute `tests` and by the gym's own checks. Never
    # shown to the model and never used as a training target.
    reference_source: str
    # Hidden: [{"args": [...], "expected": value}, ...]
    tests: list[dict[str, Any]]

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_json(cls, line: str) -> Task:
        return cls(**json.loads(line))


@dataclass(frozen=True)
class Family:
    name: str
    names: tuple[str, ...]
    params: Callable[[random.Random], dict[str, Any]]
    reference: str
    buggy: str
    cases: Callable[[random.Random, dict[str, Any]], list[list[Any]]]


def _ints(rng: random.Random, count: int, low: int = -9, high: int = 9) -> list[int]:
    return [rng.randint(low, high) for _ in range(count)]


def _lists(rng: random.Random, count: int) -> list[list[Any]]:
    return [[_ints(rng, rng.randint(0, 7))] for _ in range(count)]


_WORDS = ("ant", "bee", "cat", "dove", "eagle", "fox", "goat", "hawk", "ibis", "jay", "koala")

FAMILIES: tuple[Family, ...] = (
    Family(
        "scaled_sum",
        ("scaled_sum", "weighted_total", "sum_multiples"),
        lambda rng: {"k": rng.randint(2, 30)},
        'def {name}(n):\n    """Return k*1 + k*2 + ... + k*n for k = {k}. Return 0 when n < 1."""\n'
        "    return sum({k} * i for i in range(1, n + 1))\n",
        'def {name}(n):\n    """Return k*1 + k*2 + ... + k*n for k = {k}. Return 0 when n < 1."""\n'
        "    return sum({k} * i for i in range(1, n))\n",
        lambda rng, p: [[n] for n in (0, 1, 2, 5, rng.randint(6, 30))],
    ),
    Family(
        "clamp",
        ("clamp", "bound", "limit_value"),
        lambda rng: {"lo": (lo := rng.randint(-20, 5)), "hi": lo + rng.randint(3, 20)},
        'def {name}(x):\n    """Return x limited to the closed range [{lo}, {hi}]."""\n'
        "    return max({lo}, min({hi}, x))\n",
        'def {name}(x):\n    """Return x limited to the closed range [{lo}, {hi}]."""\n'
        "    return min({lo}, max({hi}, x))\n",
        lambda rng, p: [[p["lo"] - 5], [p["lo"]], [p["hi"]], [p["hi"] + 7], [p["lo"] + 1]],
    ),
    Family(
        "count_above",
        ("count_above", "how_many_over", "count_greater"),
        lambda rng: {"t": rng.randint(-20, 20)},
        'def {name}(xs):\n    """Return how many items in xs are strictly greater than {t}."""\n'
        "    return sum(1 for x in xs if x > {t})\n",
        'def {name}(xs):\n    """Return how many items in xs are strictly greater than {t}."""\n'
        "    return sum(1 for x in xs if x >= {t})\n",
        lambda rng, p: [[[p["t"], p["t"], p["t"] + 1]], [[p["t"]]], *_lists(rng, 3)],
    ),
    Family(
        "multiples",
        ("first_multiples", "multiples_of", "times_table"),
        lambda rng: {"m": rng.randint(2, 40)},
        'def {name}(n):\n    """Return the first n positive multiples of {m}, smallest first."""\n'
        "    return [{m} * i for i in range(1, n + 1)]\n",
        'def {name}(n):\n    """Return the first n positive multiples of {m}, smallest first."""\n'
        "    return [{m} * i for i in range(n)]\n",
        lambda rng, p: [[0], [1], [3], [rng.randint(4, 9)]],
    ),
    Family(
        "palindrome",
        ("is_palindrome", "reads_same_backwards", "mirror_word"),
        lambda rng: {"pad": rng.choice(["Level", "Racecar", "Noon", "Madam", "Refer"])},
        'def {name}(s):\n    """Return True if s reads the same backwards, ignoring letter case."""\n'
        "    t = s.lower()\n    return t == t[::-1]\n",
        'def {name}(s):\n    """Return True if s reads the same backwards, ignoring letter case."""\n'
        "    return s == s[::-1]\n",
        lambda rng, p: [[p["pad"]], ["abc"], [""], ["aa"], [rng.choice(_WORDS)]],
    ),
    Family(
        "fizz",
        ("fizz_label", "label_number", "buzz_word"),
        lambda rng: {"a": rng.choice([2, 3, 4, 6]), "b": rng.choice([5, 7, 11, 13])},
        'def {name}(n):\n    """Return "FizzBuzz" if n is divisible by both {a} and {b}, "Fizz" if only by '
        '{a}, "Buzz" if only by {b}, else str(n)."""\n'
        '    if n % {a} == 0 and n % {b} == 0:\n        return "FizzBuzz"\n'
        '    if n % {a} == 0:\n        return "Fizz"\n'
        '    if n % {b} == 0:\n        return "Buzz"\n    return str(n)\n',
        'def {name}(n):\n    """Return "FizzBuzz" if n is divisible by both {a} and {b}, "Fizz" if only by '
        '{a}, "Buzz" if only by {b}, else str(n)."""\n'
        '    if n % {a} == 0:\n        return "Fizz"\n'
        '    if n % {a} == 0 and n % {b} == 0:\n        return "FizzBuzz"\n'
        '    if n % {b} == 0:\n        return "Buzz"\n    return str(n)\n',
        lambda rng, p: [[p["a"] * p["b"]], [p["a"]], [p["b"]], [1], [p["a"] * p["b"] * 2]],
    ),
    Family(
        "running_total",
        ("running_total", "prefix_sums", "cumulative"),
        lambda rng: {"start": rng.randint(-10, 10)},
        'def {name}(xs):\n    """Return running totals of xs, each including the current item, starting '
        'from {start}."""\n'
        "    out = []\n    total = {start}\n    for x in xs:\n        total += x\n        "
        "out.append(total)\n    return out\n",
        'def {name}(xs):\n    """Return running totals of xs, each including the current item, starting '
        'from {start}."""\n'
        "    out = []\n    total = {start}\n    for x in xs:\n        out.append(total)\n        "
        "total += x\n    return out\n",
        lambda rng, p: [[[1, 2, 3]], [[]], *_lists(rng, 3)],
    ),
    Family(
        "last_items",
        ("last_items", "tail_of", "take_last"),
        lambda rng: {"k": rng.randint(1, 9)},
        'def {name}(xs):\n    """Return the last {k} items of xs (all of xs if it is shorter)."""\n'
        "    return xs[-{k}:]\n",
        'def {name}(xs):\n    """Return the last {k} items of xs (all of xs if it is shorter)."""\n'
        "    return xs[-{k} - 1:]\n",
        lambda rng, p: [[list(range(10))], [[1]], [list(range(p["k"] + 3))], *_lists(rng, 2)],
    ),
    Family(
        "long_words",
        ("long_words", "words_at_least", "filter_words"),
        lambda rng: {"n": rng.randint(3, 5)},
        'def {name}(text):\n    """Return the words of text that have at least {n} letters, in order."""\n'
        "    return [w for w in text.split() if len(w) >= {n}]\n",
        'def {name}(text):\n    """Return the words of text that have at least {n} letters, in order."""\n'
        "    return [w for w in text.split() if len(w) > {n}]\n",
        lambda rng, p: [
            [" ".join(rng.sample(_WORDS, 6))],
            ["a" * p["n"] + " b"],
            [""],
            [" ".join(rng.sample(_WORDS, 4))],
        ],
    ),
    Family(
        "mean_or",
        ("mean_or", "average_or_default", "safe_mean"),
        lambda rng: {"d": rng.randint(-20, 20)},
        'def {name}(xs):\n    """Return the arithmetic mean of xs, or {d} if xs is empty."""\n'
        "    if not xs:\n        return {d}\n    return sum(xs) / len(xs)\n",
        'def {name}(xs):\n    """Return the arithmetic mean of xs, or {d} if xs is empty."""\n'
        "    return sum(xs) / len(xs)\n",
        lambda rng, p: [[[]], [[2, 4]], [[1]], [_ints(rng, 5) or [1]]],
    ),
    Family(
        "index_of_max",
        ("index_of_max", "argmax", "position_of_largest"),
        lambda rng: {"none": rng.choice([-1, None])},
        'def {name}(xs):\n    """Return the index of the first largest item in xs, or {none} if xs is '
        'empty."""\n'
        "    if not xs:\n        return {none}\n    best = 0\n    for i, x in enumerate(xs):\n"
        "        if x > xs[best]:\n            best = i\n    return best\n",
        'def {name}(xs):\n    """Return the index of the first largest item in xs, or {none} if xs is '
        'empty."""\n'
        "    if not xs:\n        return {none}\n    best = 0\n    for i, x in enumerate(xs):\n"
        "        if x >= xs[best]:\n            best = i\n    return best\n",
        lambda rng, p: [[[3, 1, 3]], [[]], [[5, 5, 2]], [_ints(rng, 6) or [0]]],
    ),
    Family(
        "count_vowels",
        ("count_vowels", "vowel_total", "how_many_vowels"),
        lambda rng: {"extra": rng.choice(["", "y"])},
        'def {name}(s):\n    """Return how many characters of s are vowels (a, e, i, o, u{yy}), '
        'ignoring case."""\n'
        '    return sum(1 for c in s.lower() if c in "aeiou{extra}")\n',
        'def {name}(s):\n    """Return how many characters of s are vowels (a, e, i, o, u{yy}), '
        'ignoring case."""\n'
        '    return sum(1 for c in s if c in "aeiou{extra}")\n',
        lambda rng, p: [["AEIOU"], ["Sky"], [""], [rng.choice(_WORDS).upper()]],
    ),
)


def _fill(template: str, name: str, params: dict[str, Any]) -> str:
    values = dict(params)
    values["name"] = name
    values.setdefault("yy", ", y" if params.get("extra") == "y" else "")
    return template.format(**values)


def _call(source: str, entry: str, args: list[Any]) -> Any:
    namespace: dict[str, Any] = {}
    exec(source, namespace)  # trusted reference code written in this file
    return namespace[entry](*args)


def _candidates(rng: random.Random) -> Iterator[Task]:
    while True:
        family = rng.choice(FAMILIES)
        params = family.params(rng)
        name = rng.choice(family.names)
        reference = _fill(family.reference, name, params)
        buggy = _fill(family.buggy, name, params)
        cases = family.cases(rng, params)
        tests = []
        for args in cases:
            expected = _call(reference, name, args)
            tests.append({"args": args, "expected": expected})
        if not _bug_is_visible(buggy, name, tests):
            continue
        key = json.dumps([family.name, params], sort_keys=True)
        digest = hashlib.sha256(key.encode()).hexdigest()[:10]
        yield Task(
            id=f"{family.name}-{digest}",
            split="",
            family=family.name,
            entry_point=name,
            prompt=PROMPT.format(source=buggy),
            buggy_source=buggy,
            reference_source=reference,
            tests=tests,
        )


def _bug_is_visible(buggy: str, name: str, tests: list[dict[str, Any]]) -> bool:
    for test in tests:
        try:
            if _call(buggy, name, test["args"]) != test["expected"]:
                return True
        except Exception:
            return True
    return False


def generate(
    seed: int = GYM_SEED, train: int = TRAIN_SIZE, heldout: int = HELDOUT_SIZE
) -> dict[str, list[Task]]:
    """Distinct (family, parameters) tasks, split into train and held-out."""

    rng = random.Random(seed)
    seen: set[str] = set()
    tasks: list[Task] = []
    for task in _candidates(rng):
        key = task.id.split("-", 1)[1]
        if key in seen:
            continue
        seen.add(key)
        tasks.append(task)
        if len(tasks) == train + heldout:
            break
    random.Random(seed + 1).shuffle(tasks)
    return {
        "train": [_with_split(task, "train") for task in tasks[:train]],
        "heldout": [_with_split(task, "heldout") for task in tasks[train:]],
    }


def _with_split(task: Task, split: str) -> Task:
    return Task(**{**asdict(task), "split": split})


def write(directory: Path = GYM_DIR, seed: int = GYM_SEED) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    paths = []
    for split, tasks in generate(seed).items():
        path = directory / f"{split}.jsonl"
        path.write_text("".join(task.to_json() + "\n" for task in tasks), encoding="utf-8")
        paths.append(path)
    return paths


def load_split(split: str, directory: Path = GYM_DIR) -> list[Task]:
    if split not in SPLITS:
        raise ValueError(f"split must be one of {SPLITS}")
    path = directory / f"{split}.jsonl"
    tasks = [Task.from_json(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    if any(task.split != split for task in tasks):
        raise ValueError(f"{path} holds a task from another split")
    return tasks


def training_tasks(directory: Path = GYM_DIR) -> list[Task]:
    """The only way training gets tasks. Refuses anything that is also held out."""

    train = load_split("train", directory)
    heldout = load_split("heldout", directory)
    held_ids = {task.id for task in heldout}
    held_sources = {task.buggy_source for task in heldout}
    leaked = [t.id for t in train if t.id in held_ids or t.buggy_source in held_sources]
    if leaked:
        raise ValueError(f"held-out tasks found in the training split: {leaked[:5]}")
    return train


if __name__ == "__main__":
    for written in write():
        print(f"wrote {written}")
