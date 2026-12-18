# Sharing a document and a private channel

Ada creates `plan.md` and shares it with Bo. Bo invites Cy to a private channel. After Cy accepts, Cy sends a message and Bo adds text to the plan.

A Python function supplies the replies for all three [model participants](../../docs/concepts.md#8-model-participants). The [project](package.py) selects this function with `source="fixture"`. All costs are simulated.

## Run

From the repository root, run the example offline. Choose a new output folder for each run.

```sh
mkdir -p ../mase-runs
uv run --locked python examples/llm_group/run.py --output ../mase-runs/llm_group
uv run --locked mase verify-run ../mase-runs/llm_group
```

## Check the result

The run produces one message and two document versions.

- In `transcripts/Ada.md`, find the tool calls that create and share the document.
- Compare `tables/actions.csv` with `tables/documents.csv`. Bo appends text in round 2.
- Find Cy’s message in `tables/messages.csv`. Check the model turns and request costs in `tables/turns.csv` and `tables/dispatches.csv`.

For requests to a provider, see [model experiments](../../docs/model-experiments.md).
