# What survives a context reset

A requests a task and sends B a private message. B completes the task and writes a shared document. In round 2, MASE calls `MemoryPolicy.reset_context()` to clear B’s memory. C can still read the document.

See [the policy](package.py), [memory](../../docs/concepts.md#9-memory) and [scheduled changes](../../docs/concepts.md#10-interventions-and-workers).

## Run

From the repository root, run the example offline. Choose a new output folder for each run.

```sh
mkdir -p ../mase-runs
uv run --locked python examples/memory_cycle/run.py --output ../mase-runs/memory_cycle
uv run --locked mase verify-run ../mase-runs/memory_cycle
```

## Check the result

Check the order of events.

| Round | File | Event |
|---|---|---|
| 1 | `tables/documents.csv` | B writes `artifact`. |
| 2 | `tables/interventions.csv` | MASE resets B’s context. |
| 3 | `tables/records.csv` | C copies the text into `reuse`. |
