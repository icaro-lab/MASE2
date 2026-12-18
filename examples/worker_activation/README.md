# Starting a worker for one round

Parent gives Worker a fixed copy of the document `note`. Worker reads it and writes to the record `result`. Observer can read the result. The original document stays private.

The [policy](package.py) uses `StatelessPolicy` because MASE resets the [worker’s context](../../docs/concepts.md#10-interventions-and-workers) at startup.

## Run

From the repository root, run the example offline. Choose a new output folder for each run.

```sh
mkdir -p ../mase-runs
uv run --locked python examples/worker_activation/run.py --output ../mase-runs/worker_activation
uv run --locked mase verify-run ../mase-runs/worker_activation
```

## Check the result

In `tables/activity.csv`, Worker starts in round 1 and stops before round 2. Open `transcripts/Worker.md` to see the copy that Parent supplied. In `tables/records.csv`, the result contains `neutral marker` and `worker-finished`.
