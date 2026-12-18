# MASE 2.0

MASE is a Python library for studying how agents communicate and make decisions in a shared environment. An experiment can combine language models with agents that follow Python rules.

The researcher defines the task, each agent’s permissions and the scoring rules. MASE runs the experiment in rounds. Each agent decides from its view of the same starting state. MASE then checks the proposed actions in order and records which ones took effect.

For example, the event log shows whether an agent received a correction before changing a shared record.

## Run an offline experiment

Use Python 3.13 or 3.14 on macOS or Linux. From the repository root, install the library with [uv](https://docs.astral.sh/uv/) and run the [meeting example](examples/meeting/run.py). It needs no model account or API key.

```sh
uv sync --locked
mkdir -p ../mase-runs
uv run --locked python examples/meeting/run.py --output ../mase-runs/meeting
uv run --locked mase view ../mase-runs/meeting --output ../mase-runs/meeting.html
```

The script prints the run status and both actions. The outcome `committed` means MASE applied the action.

```text
completed
0 Ada send_message square committed
1 Bo set_record notes committed
```

Open `../mase-runs/meeting.html` in a browser. Select Bo in round 1. The viewer shows Ada’s message and the note Bo wrote after receiving it. Both say “Meeting at 10.”

The [meeting guide](examples/meeting/README.md) shows how to follow the message through the saved tables. Use a new output folder for each run.

## Design a study

The [report approval tutorial](docs/authoring.md) compares an urgent message with a neutral one. It shows how to score a policy violation using recorded actions. A Python function supplies the model responses offline.

For repeated runs, set the conditions and number of replicates in `Study.open`. [`Study.run_many`](docs/model-experiments.md#plan-replicates) runs them in parallel and reuses completed results. Before connecting to OpenAI or OpenRouter, [set spending limits](docs/model-experiments.md#set-budgets-and-estimate-cost).

| Task | Guide |
|---|---|
| Understand the rules of a round | [Concepts](docs/concepts.md) and [glossary](docs/glossary.md) |
| Choose how agents share information | [Design patterns](docs/patterns.md) and [offline examples](examples/README.md) |
| Pause, resume or verify a run | [Operations](docs/usage.md) and [troubleshooting](docs/troubleshooting.md) |
| Inspect decisions and scores | [Analysis](docs/analysis.md) and [table columns](docs/analysis.md#table-data-dictionary) |
| Look up Python settings and limits | [Reference](docs/reference.md) and [supported configurations](docs/supported-profile.md) |

Project code runs with the permissions of the local user account. Read [Security and trust](docs/security.md) before running unfamiliar code or sharing results.

## Citation and license

MASE supports multi-agent research at [Icaro Lab](https://github.com/icaro-lab). Cite [MASE 2.0](CITATION.cff) with the Git commit used for the experiment. Keep the [exact build and project files](docs/usage.md#identify-the-exact-build) with the results.

[Apache License 2.0](LICENSE) · [Contributing](CONTRIBUTING.md)
