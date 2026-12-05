# 90-second demo

Record this on a Mac, in a terminal, from a checkout that already has Postgres and the sandbox image. The script below is what to type and what to say. [scripts/demo.sh](../scripts/demo.sh) runs the same sequence with the fake provider so you can rehearse without spending anything. `scripts/demo.sh anthropic` uses Claude Haiku 5.5 and does spend a few calls.

Before you hit record:

```zsh
docker compose up -d --wait
docker build -t conductor-sandbox:local docker
uv sync --all-groups
uv run conductor db init
```

Fake is the default. You do not need `ANTHROPIC_API_KEY` for that path. Resume is in this demo because `conductor resume` already continues from the last committed event on `main`.

`RUN_ID` below is the id the previous command printed. The automated script reads it for you.

## 0:00–0:08

Say: "Conductor stores an agent run as events in Postgres. This demo uses the fake provider, so it costs nothing. The same commands work with Anthropic."

## 0:08–0:25

Type:

```zsh
uv run conductor run "Create a file named hello.txt whose contents are exactly: hello from conductor" --provider fake --model fake-model --sandbox docker
```

Say: "The tool ran in a container, not on this machine. The process prints the event log: the run started, the model asked for a file write, the observation came back, the run completed."

## 0:25–0:32

Type:

```zsh
uv run conductor show RUN_ID
```

Say: "That log is the run. The process can die. The row does not."

## 0:32–0:48

Type:

```zsh
uv run conductor run "Create a file named hello.txt whose contents are exactly: hello from conductor" --provider fake --model fake-model --sandbox docker --crash-after observation
```

Say: "This flag stops on purpose after the file write is committed. The process exits 3. The run is still `running`. `hello.txt` is already on disk. Nothing has been rolled back."

## 0:48–0:62

Type:

```zsh
uv run conductor resume RUN_ID
uv run conductor show RUN_ID
```

Say: "Resume is a new process. It folds the log and continues. There is still one file write. It does not do that work again. The only new step is the final answer."

A crash before the observation is different: that one tool can run again, because its result was never committed. This demo does not show that case. The cache case, a kill after the model answered and before the event was appended, is also real and also not in these 90 seconds.

## 0:62–0:75

Type:

```zsh
uv run conductor run "Create a file named hello.txt whose contents are exactly: hello from conductor" --provider fake --model fake-model --sandbox docker --max-steps 1
```

Say: "Four caps are on by default: dollars, tokens, wall time, and steps. The step cap here is 1. The tool from that call still runs. The next model call does not. The process exits 2, and the log ends in `BudgetExceeded`. The dollar cap is the same mechanism. The default is 5 cents a run. Fake is priced at zero, so the step cap is the one you can see."

## 0:75–0:90

Type:

```zsh
uv run conductor eval run --provider fake --model fake-model --sandbox docker --tasks write-hello --k 1 --concurrency 1 --results-dir results/demo
uv run conductor eval report EVAL_JSON
```

Say: "A checker reads the workspace. It does not ask a model whether the task passed. CI runs all 20 tasks this way, in Docker, and fails the pull request if a task that used to pass stops passing. The Anthropic measurement, 20 out of 20 at about a cent, is in BENCHMARKS.md. k equals 3 is planned. It has not been run."

`EVAL_JSON` is the `json:` path the eval printed.

## Terminal GIF

[demo.tape](demo.tape) is a [VHS](https://github.com/charmbracelet/vhs) tape of the same commands. It is not rendered in this repository.

```zsh
brew install vhs
vhs docs/demo.tape
```
