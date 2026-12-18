# Following a correction along two routes

A sends the same information to B and C. Both forward it to D. When A corrects the source record, the correction follows the same routes. B also sends information from a second source.

Each message includes a source identifier and a version number. See [network topologies](../../docs/patterns.md#network-topologies).

## Run

From the repository root, run the example offline. Choose a new output folder for each run.

```sh
mkdir -p ../mase-runs
uv run --locked python examples/source_routes/run.py --output ../mase-runs/source_routes
uv run --locked mase verify-run ../mase-runs/source_routes
```

## Check the result

The run contains nine messages. To trace the correction, follow `source-one`.

1. In `tables/actions.csv`, find A’s change to the record in round 1.
2. In `tables/messages.csv`, find the versions that B and C forwarded to D.
3. Match each message’s `sequence` to `source_sequence` in `tables/deliveries.csv`. D receives the original copies in round 2 and the corrections in round 4.

The sender supplies the source and version. Check these claims against the recorded changes.
