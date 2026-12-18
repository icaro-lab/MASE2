# Voting in phases

Eight model participants choose among A, B and C. A Python function supplies their messages and votes offline. The study repeats a four-round cycle three times.

1. From the second cycle onward, each voter receives the previous result in a private record.
2. Each voter sends one message to its partner through a private channel. The pairs change each cycle.
3. Voters use the custom action `cast_vote` to write their private ballots.
4. A scripted participant counts the votes and records the totals.

A clerk writes the next phase to the `phase` record one round in advance. Each voter has one action per round. With `memory_rounds=0`, voters can still read their feedback records. See [communication and private decisions](../../docs/patterns.md#phased-communication-and-private-decisions).

## Run

Run the example offline from the repository root. Choose a new output folder for each run.

```sh
mkdir -p ../mase-runs
uv run --locked python examples/phased_votes/run.py --output ../mase-runs/phased_votes
uv run --locked mase verify-run ../mase-runs/phased_votes
```

## Check the result

- In `tables/actions.csv`, count the rows for `cast_vote` with outcome `committed`. Expect 24 votes across three cycles.
- Match `sequence` in `tables/messages.csv` to `source_sequence` in `tables/deliveries.csv`.
- Find the `tally` records in rounds 3, 7 and 11 in `tables/records.csv`. Compare each result with the feedback in the next cycle, if any.
