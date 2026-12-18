# Transfers between accounts

A shared ledger starts with 11 units. Treasurer can add units with `ledger_credit`. Alice can transfer units to Bob with `ledger_transfer`. The [custom actions](../../docs/concepts.md#11-custom-actions) in [package.py](package.py) reject invalid requests.

The ledger uses artificial units. MASE tracks provider charges separately.

## Run

From the repository root, run the example offline. Choose a new output folder for each run.

```sh
mkdir -p ../mase-runs
uv run --locked python examples/resource_conservation/run.py --output ../mase-runs/resource_conservation
uv run --locked mase verify-run ../mase-runs/resource_conservation
```

## Check the result

Check both actions in `tables/actions.csv` and their effects in `tables/records.csv`.

| Event | Alice | Bob | Total units |
|---|---:|---:|---:|
| Initial balances | 10 | 1 | 11 |
| Treasurer adds 4 units in round 0 | 14 | 1 | 15 |
| Alice sends Bob 3 units in round 1 | 11 | 4 | 15 |

The scorer checks that the final total equals the initial total plus the credits. Find `total-units` and the cited events in `results/score.json`.
