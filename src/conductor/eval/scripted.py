"""The fake provider the eval gate runs.

`conductor run --provider fake` stays on the hello.txt demo script. That
script cannot solve the other nineteen tasks, so a gate that used it would
only protect `write-hello`.

`conductor eval run --provider fake` replays each task's `gold.json` instead.
The script is deterministic, it costs nothing, and it goes through the same
loop, executor, and checker a model would. A sandbox or checker change that
rejects a known-good solution fails the gate. The pass count is not a model
score. ADR 0007 says the gold files are a checker oracle, and that is still
what they are: CI is checking the oracle still fits through the sandbox.
"""

from __future__ import annotations

from conductor.eval.tasks import Task, load_gold
from conductor.models.fake import FakeProvider, ScriptStep


def scripted_provider(task: Task) -> FakeProvider:
    steps: list[ScriptStep] = []
    for index, item in enumerate(load_gold(task)):
        has_answer = "answer" in item
        has_tool = "tool" in item
        if has_answer and not has_tool:
            steps.append(ScriptStep(answer=str(item["answer"])))
            continue
        if has_tool and not has_answer:
            arguments = item.get("arguments") or {}
            if not isinstance(arguments, dict):
                raise ValueError(f"{task.id} gold step {index} arguments must be an object")
            steps.append(ScriptStep(tool_name=str(item["tool"]), arguments=dict(arguments)))
            continue
        raise ValueError(f"{task.id} gold step {index} needs a tool or an answer, not both")
    if not steps:
        raise ValueError(f"{task.id} gold.json is empty")
    return FakeProvider(script=tuple(steps))
