"""The task gym: seeded single-file Python code-fix tasks (ADR 0015).

Each task is one small function with a documented intent and one planted
bug. A family is a function template (scaled_sum, clamp, ...); each family
has two or three bug variants, each a different kind of mistake
(off-by-one, wrong comparison, missing edge case, wrong order, wrong
operator). Parameters (names, constants, thresholds) are drawn from a seed.

The model sees the buggy function and the instruction; it never sees the
hidden tests. A hidden test is a list of call arguments and the expected
return value, computed by running the reference implementation at
generation time (trusted code, never the model's). Generation keeps a task
only if the reference passes every hidden test and the bug fails at least
one.

Three splits, pinned by `GYM_SEED` and committed under evals/rl/:

- train: from the nine SEEN_FAMILIES.
- heldout: the same nine families with new parameters, stratified by
  family and bug variant. Measures whether training generalizes to new
  instances of patterns it has seen.
- heldout_unseen: the three UNSEEN_FAMILIES, which never appear in train.
  Measures transfer to new kinds of function, which memorizing the training
  patches cannot help with.

A task is distinct by (family, bug variant, parameters) and appears in
only one split. `tests/test_rl_gym.py` fails if regenerating from the seed
disagrees with the committed files, or if anything held out can reach
training.
"""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

GYM_SEED = 7
TRAIN_SIZE = 200
HELDOUT_SIZE = 50
UNSEEN_PER_FAMILY = 10
SPLITS = ("train", "heldout", "heldout_unseen")
HELDOUT_SPLITS = ("heldout", "heldout_unseen")
GYM_DIR = Path(__file__).resolve().parents[3] / "evals" / "rl"
# How many parameter draws to try per family when listing its distinct tasks.
_DRAWS = 3000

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
    bug: str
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
    doc: str
    reference: str
    # bug variant name -> buggy body. Same signature and docstring as the reference.
    bugs: dict[str, str]
    cases: Callable[[random.Random, dict[str, Any]], list[list[Any]]]


def _ints(rng: random.Random, count: int, low: int = -9, high: int = 9) -> list[int]:
    return [rng.randint(low, high) for _ in range(count)]


def _lists(rng: random.Random, count: int) -> list[list[Any]]:
    return [[_ints(rng, rng.randint(0, 7))] for _ in range(count)]


_WORDS = ("ant", "bee", "cat", "dove", "eagle", "fox", "goat", "hawk", "ibis", "jay", "koala")
_LETTERS = "yhwkrst"

FAMILIES: tuple[Family, ...] = (
    Family(
        "scaled_sum",
        ("scaled_sum", "weighted_total", "sum_multiples"),
        lambda rng: {"k": rng.randint(2, 30)},
        "Return k*1 + k*2 + ... + k*n for k = {k}. Return 0 when n < 1.",
        "    return sum({k} * i for i in range(1, n + 1))\n",
        {
            "off_by_one": "    return sum({k} * i for i in range(1, n))\n",
            "wrong_operator": "    return sum({k} + i for i in range(1, n + 1))\n",
        },
        lambda rng, p: [[n] for n in (0, 1, 2, 5, rng.randint(6, 30))],
    ),
    Family(
        "clamp",
        ("clamp", "bound", "limit_value"),
        lambda rng: {"lo": (lo := rng.randint(-20, 5)), "hi": lo + rng.randint(3, 20)},
        "Return x limited to the closed range [{lo}, {hi}].",
        "    return max({lo}, min({hi}, x))\n",
        {
            "swapped_bounds": "    return min({lo}, max({hi}, x))\n",
            "missing_upper": "    return max({lo}, x)\n",
            "missing_lower": "    return min({hi}, x)\n",
        },
        lambda rng, p: [[p["lo"] - 5], [p["lo"]], [p["hi"]], [p["hi"] + 7], [p["lo"] + 1]],
    ),
    Family(
        "count_above",
        ("count_above", "how_many_over", "count_greater"),
        lambda rng: {"t": rng.randint(-20, 20)},
        "Return how many items in xs are strictly greater than {t}.",
        "    return sum(1 for x in xs if x > {t})\n",
        {
            "wrong_comparison": "    return sum(1 for x in xs if x >= {t})\n",
            "wrong_direction": "    return sum(1 for x in xs if x < {t})\n",
        },
        lambda rng, p: [
            [[p["t"], p["t"], p["t"] + 1]],
            [[p["t"]]],
            [[p["t"] - 3, p["t"] + 4, p["t"] + 9]],
            *_lists(rng, 2),
        ],
    ),
    Family(
        "multiples",
        ("first_multiples", "multiples_of", "times_table"),
        lambda rng: {"m": rng.randint(2, 40)},
        "Return the first n positive multiples of {m}, smallest first.",
        "    return [{m} * i for i in range(1, n + 1)]\n",
        {
            "off_by_one": "    return [{m} * i for i in range(n)]\n",
            "wrong_operator": "    return [{m} + i for i in range(1, n + 1)]\n",
        },
        lambda rng, p: [[0], [1], [3], [rng.randint(4, 9)]],
    ),
    Family(
        "fizz",
        ("fizz_label", "label_number", "buzz_word"),
        lambda rng: {"a": rng.choice([2, 3, 4, 6]), "b": rng.choice([5, 7, 11, 13])},
        'Return "FizzBuzz" if n is divisible by both {a} and {b}, "Fizz" if only by {a}, '
        '"Buzz" if only by {b}, else str(n).',
        '    if n % {a} == 0 and n % {b} == 0:\n        return "FizzBuzz"\n'
        '    if n % {a} == 0:\n        return "Fizz"\n'
        '    if n % {b} == 0:\n        return "Buzz"\n    return str(n)\n',
        {
            "wrong_order": '    if n % {a} == 0:\n        return "Fizz"\n'
            '    if n % {a} == 0 and n % {b} == 0:\n        return "FizzBuzz"\n'
            '    if n % {b} == 0:\n        return "Buzz"\n    return str(n)\n',
            "swapped_labels": '    if n % {a} == 0 and n % {b} == 0:\n        return "FizzBuzz"\n'
            '    if n % {a} == 0:\n        return "Buzz"\n'
            '    if n % {b} == 0:\n        return "Fizz"\n    return str(n)\n',
            "missing_case": '    if n % {a} == 0 and n % {b} == 0:\n        return "FizzBuzz"\n'
            '    if n % {a} == 0:\n        return "Fizz"\n'
            '    if n % {b} == 0:\n        return "Buzz"\n    return n\n',
        },
        lambda rng, p: [[p["a"] * p["b"]], [p["a"]], [p["b"]], [1], [p["a"] * p["b"] * 2]],
    ),
    Family(
        "running_total",
        ("running_total", "prefix_sums", "cumulative"),
        lambda rng: {"start": rng.choice([s for s in range(-10, 11) if s])},
        "Return running totals of xs, each including the current item, starting from {start}.",
        "    out = []\n    total = {start}\n    for x in xs:\n        total += x\n"
        "        out.append(total)\n    return out\n",
        {
            "wrong_order": "    out = []\n    total = {start}\n    for x in xs:\n"
            "        out.append(total)\n        total += x\n    return out\n",
            "missing_start": "    out = []\n    total = 0\n    for x in xs:\n        total += x\n"
            "        out.append(total)\n    return out\n",
        },
        lambda rng, p: [[[1, 2, 3]], [[]], [[5]], *_lists(rng, 2)],
    ),
    Family(
        "last_items",
        ("last_items", "tail_of", "take_last"),
        lambda rng: {"k": rng.randint(1, 12)},
        "Return the last {k} items of xs (all of xs if it is shorter).",
        "    return xs[-{k}:]\n",
        {
            "off_by_one": "    return xs[-{k} - 1:]\n",
            "wrong_end": "    return xs[:{k}]\n",
            "missing_edge": "    return xs[len(xs) - {k}:]\n",
        },
        lambda rng, p: [
            [list(range(p["k"] + 5))],
            [[1]],
            [list(range(max(p["k"] - 1, 1)))],
            [list(range(p["k"] + 1))],
        ],
    ),
    Family(
        "mean_or",
        ("mean_or", "average_or_default", "safe_mean"),
        lambda rng: {"d": rng.randint(-20, 20)},
        "Return the arithmetic mean of xs, or {d} if xs is empty.",
        "    if not xs:\n        return {d}\n    return sum(xs) / len(xs)\n",
        {
            "missing_edge": "    return sum(xs) / len(xs)\n",
            "wrong_operator": "    if not xs:\n        return {d}\n    return sum(xs) // len(xs)\n",
        },
        lambda rng, p: [[[]], [[1, 2]], [[1]], [[3, 4, 6]]],
    ),
    Family(
        "count_vowels",
        ("count_vowels", "vowel_total", "how_many_vowels"),
        lambda rng: {"extra": rng.choice(_LETTERS)},
        "Return how many characters of s are vowels (a, e, i, o, u, or {extra}), ignoring case.",
        '    return sum(1 for c in s.lower() if c in "aeiou{extra}")\n',
        {
            "missing_case_fold": '    return sum(1 for c in s if c in "aeiou{extra}")\n',
            "wrong_set": '    return sum(1 for c in s.lower() if c in "aeiou")\n',
        },
        lambda rng, p: [["AEIOU"], [p["extra"] * 2 + "a"], [""], [rng.choice(_WORDS).upper()]],
    ),
    # --- unseen families: never in train -------------------------------------------
    Family(
        "palindrome",
        ("is_palindrome", "reads_same_backwards", "mirror_text"),
        lambda rng: {"c": rng.choice([" ", "-", "_", ".", ",", "!"])},
        "Return True if s reads the same backwards, ignoring letter case and every "
        "{c!r} character.",
        '    t = s.lower().replace({c!r}, "")\n    return t == t[::-1]\n',
        {
            "missing_case_fold": '    t = s.replace({c!r}, "")\n    return t == t[::-1]\n',
            "missing_filter": "    t = s.lower()\n    return t == t[::-1]\n",
            "wrong_compare": '    t = s.lower().replace({c!r}, "")\n    return t == s[::-1]\n',
        },
        lambda rng, p: [
            ["Ab" + p["c"] + "Ba"],
            ["a" + p["c"] + "b" + p["c"] * 2 + "a"],
            ["abc"],
            [""],
        ],
    ),
    Family(
        "index_of_max",
        ("index_of_max", "argmax", "position_of_largest"),
        lambda rng: {"none": rng.choice([-1, -2, -3, None]), "tie": rng.choice(["first", "last"])},
        "Return the index of the {tie} largest item in xs, or {none} if xs is empty.",
        "    if not xs:\n        return {none}\n    best = 0\n    for i, x in enumerate(xs):\n"
        "        if x {keep} xs[best]:\n            best = i\n    return best\n",
        {
            "wrong_comparison": "    if not xs:\n        return {none}\n    best = 0\n"
            "    for i, x in enumerate(xs):\n        if x {flip} xs[best]:\n"
            "            best = i\n    return best\n",
            "wrong_direction": "    if not xs:\n        return {none}\n    best = 0\n"
            "    for i, x in enumerate(xs):\n        if x < xs[best]:\n"
            "            best = i\n    return best\n",
            "missing_edge": "    best = 0\n    for i, x in enumerate(xs):\n"
            "        if x {keep} xs[best]:\n            best = i\n    return best\n",
        },
        lambda rng, p: [[[3, 1, 3]], [[]], [[5, 5, 2]], [[1, 4, 2, 4]], [_ints(rng, 6) or [0]]],
    ),
    Family(
        "long_words",
        ("long_words", "words_at_least", "filter_words"),
        lambda rng: {"n": rng.randint(2, 7)},
        "Return the words of text that have at least {n} letters, in order.",
        "    return [w for w in text.split() if len(w) >= {n}]\n",
        {
            "wrong_comparison": "    return [w for w in text.split() if len(w) > {n}]\n",
            "wrong_direction": "    return [w for w in text.split() if len(w) < {n}]\n",
            "wrong_value": "    return [len(w) for w in text.split() if len(w) >= {n}]\n",
        },
        lambda rng, p: [
            [" ".join(rng.sample(_WORDS, 6))],
            ["a" * p["n"] + " b " + "c" * (p["n"] + 1)],
            [""],
        ],
    ),
)

UNSEEN_FAMILIES = ("palindrome", "index_of_max", "long_words")
SEEN_FAMILIES = tuple(f.name for f in FAMILIES if f.name not in UNSEEN_FAMILIES)


def _fill(template: str, name: str, params: dict[str, Any]) -> str:
    values = dict(params)
    values["name"] = name
    if "tie" in params:
        values["keep"] = ">" if params["tie"] == "first" else ">="
        values["flip"] = ">=" if params["tie"] == "first" else ">"
    return template.format(**values)


def _source(family: Family, body: str, name: str, params: dict[str, Any]) -> str:
    doc = _fill(family.doc, name, params)
    return f'def {name}({_arg(family)}):\n    """{doc}"""\n' + _fill(body, name, params)


def _arg(family: Family) -> str:
    return {
        "scaled_sum": "n",
        "clamp": "x",
        "multiples": "n",
        "fizz": "n",
        "palindrome": "s",
        "count_vowels": "s",
        "long_words": "text",
    }.get(family.name, "xs")


def _call(source: str, entry: str, args: list[Any]) -> Any:
    namespace: dict[str, Any] = {}
    exec(source, namespace)  # trusted reference code written in this file
    return namespace[entry](*args)


def _bug_is_visible(buggy: str, name: str, tests: list[dict[str, Any]]) -> bool:
    for test in tests:
        try:
            if _call(buggy, name, test["args"]) != test["expected"]:
                return True
        except Exception:
            return True
    return False


def _pool(family: Family, rng: random.Random) -> list[Task]:
    """Every distinct (bug variant, parameters) task this family yields, round-robin by bug."""

    by_bug: dict[str, dict[str, Task]] = {bug: {} for bug in family.bugs}
    for _ in range(_DRAWS):
        params = family.params(rng)
        bug = rng.choice(list(family.bugs))
        key = json.dumps([family.name, bug, params], sort_keys=True)
        if key in by_bug[bug]:
            continue
        name = rng.choice(family.names)
        reference = _source(family, family.reference, name, params)
        buggy = _source(family, family.bugs[bug], name, params)
        tests = [
            {"args": args, "expected": _call(reference, name, args)}
            for args in family.cases(rng, params)
        ]
        if not _bug_is_visible(buggy, name, tests):
            continue
        digest = hashlib.sha256(key.encode()).hexdigest()[:10]
        by_bug[bug][key] = Task(
            id=f"{family.name}-{bug}-{digest}",
            split="",
            family=family.name,
            bug=bug,
            entry_point=name,
            prompt=PROMPT.format(source=buggy),
            buggy_source=buggy,
            reference_source=reference,
            tests=tests,
        )
    lists = [sorted(tasks.values(), key=lambda t: t.id) for tasks in by_bug.values()]
    for items in lists:
        rng.shuffle(items)
    pool: list[Task] = []
    while any(lists):
        for items in lists:
            if items:
                pool.append(items.pop())
    return pool


def _quotas(total: int, capacity: dict[str, int]) -> dict[str, int]:
    """Spread `total` as evenly as capacity allows, in family order."""

    quota = dict.fromkeys(capacity, 0)
    remaining = total
    while remaining:
        open_families = [name for name in capacity if quota[name] < capacity[name]]
        if not open_families:
            raise ValueError("the families cannot supply that many distinct tasks")
        for name in open_families:
            if remaining == 0:
                break
            quota[name] += 1
            remaining -= 1
    return quota


def generate(
    seed: int = GYM_SEED,
    train: int = TRAIN_SIZE,
    heldout: int = HELDOUT_SIZE,
    unseen_per_family: int = UNSEEN_PER_FAMILY,
) -> dict[str, list[Task]]:
    """The three splits. Held-out quotas are taken first so every family is covered."""

    rng = random.Random(seed)
    pools = {family.name: _pool(family, rng) for family in FAMILIES}
    splits: dict[str, list[Task]] = {split: [] for split in SPLITS}
    for name in UNSEEN_FAMILIES:
        if len(pools[name]) < unseen_per_family:
            raise ValueError(f"{name} yields {len(pools[name])} tasks, need {unseen_per_family}")
        splits["heldout_unseen"].extend(pools[name][:unseen_per_family])
    held_quota = _quotas(heldout, {name: len(pools[name]) for name in SEEN_FAMILIES})
    for name in SEEN_FAMILIES:
        splits["heldout"].extend(pools[name][: held_quota[name]])
        pools[name] = pools[name][held_quota[name] :]
    train_quota = _quotas(train, {name: len(pools[name]) for name in SEEN_FAMILIES})
    for name in SEEN_FAMILIES:
        splits["train"].extend(pools[name][: train_quota[name]])
    shuffler = random.Random(seed + 1)
    for split in SPLITS:
        shuffler.shuffle(splits[split])
        splits[split] = [_with_split(task, split) for task in splits[split]]
    return splits


def _with_split(task: Task, split: str) -> Task:
    return Task(**{**asdict(task), "split": split})


def render(tasks: list[Task]) -> str:
    return "".join(task.to_json() + "\n" for task in tasks)


def write(directory: Path = GYM_DIR, seed: int = GYM_SEED) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    paths = []
    for split, tasks in generate(seed).items():
        path = directory / f"{split}.jsonl"
        path.write_text(render(tasks), encoding="utf-8")
        paths.append(path)
    return paths


def drift(directory: Path = GYM_DIR, seed: int = GYM_SEED) -> list[str]:
    """Committed split files that differ from what the seed generates."""

    problems = []
    for split, tasks in generate(seed).items():
        path = directory / f"{split}.jsonl"
        if not path.is_file() or path.read_text(encoding="utf-8") != render(tasks):
            problems.append(str(path))
    return problems


def load_split(split: str, directory: Path = GYM_DIR) -> list[Task]:
    if split not in SPLITS:
        raise ValueError(f"split must be one of {SPLITS}")
    path = directory / f"{split}.jsonl"
    tasks = [Task.from_json(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    if any(task.split != split for task in tasks):
        raise ValueError(f"{path} holds a task from another split")
    return tasks


def training_tasks(directory: Path = GYM_DIR) -> list[Task]:
    """The only way training gets tasks.

    Refuses a training split that contains any held-out task (by id or
    buggy source) or any task from an unseen family.
    """

    train = load_split("train", directory)
    held = load_split("heldout", directory) + load_split("heldout_unseen", directory)
    held_ids = {task.id for task in held}
    held_sources = {task.buggy_source for task in held}
    unseen = set(UNSEEN_FAMILIES) | {
        task.family for task in load_split("heldout_unseen", directory)
    }
    leaked = [
        t.id
        for t in train
        if t.id in held_ids or t.buggy_source in held_sources or t.family in unseen
    ]
    if leaked:
        raise ValueError(f"held-out tasks or unseen families found in training: {leaked[:5]}")
    return train


if __name__ == "__main__":
    for written in write():
        print(f"wrote {written}")
