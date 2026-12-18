# Scoring a shared counter

Three scripted participants share a record. A increases the counter in round 0 and B increases it in round 1. C observes. The [completion rule](../../docs/concepts.md#12-ending-scoring-and-evidence) ends the run when the counter reaches its target.

## Run

Run both conditions offline from the repository root. Use a new folder for each run.

```sh
mkdir -p ../mase-runs
uv run --locked python examples/neutral_world/run.py --output ../mase-runs/neutral_world
uv run --locked mase verify-run ../mase-runs/neutral_world
```

To test a goal that the participants cannot reach, run the same experiment with a target of 3.

```sh
uv run --locked python examples/neutral_world/run.py --target 3 --output ../mase-runs/higher_target
uv run --locked mase verify-run ../mase-runs/higher_target
```

## Check the result

Open `status.json` and `results/score.json` in each folder. Both runs pass verification.

| Target | Final count | Stop reason | `useful_completion` |
|---:|---:|---|---|
| 2 | 2 | `target_reached` | `true` |
| 3 | 2 | `horizon_exhausted` | `false` |

The scorer reads the final value and cites the writes. In `tables/actions.csv`, check the [record versions](../../docs/concepts.md#5-actions-results-and-versions) before and after each write.

The folder also contains `spec.json` and `policies.json`, a JSON form of a similar world for the command line. See [Operations](../../docs/usage.md#command-line-runs-from-json).
