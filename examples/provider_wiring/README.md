# Pause and resume a model run

A Python function supplies the model’s reply offline. In round 0, the model participant writes `wiring-ok` to the record `signal`. A second participant can read it in round 1.

Run the following commands from the repository root. The first process pauses after round 0. A second process resumes the same run.

```sh
mkdir -p ../mase-runs
uv run --locked python examples/provider_wiring/run.py --output ../mase-runs/provider-check --pause-after-round 0
uv run --locked mase checkpoint ../mase-runs/provider-check
uv run --locked python examples/provider_wiring/run.py --output ../mase-runs/provider-check --resume
uv run --locked mase inspect ../mase-runs/provider-check
uv run --locked mase verify-run ../mase-runs/provider-check
```

Check `tables/actions.csv` for one write to `signal`. The resumed run reuses the saved response. The world and accounting logs in `evidence/` preserve the events and requests. See [pause and resume](../../docs/usage.md#pause-and-resume) for recovery rules.

Set `--wall-limit-seconds` for the whole run and `--request-timeout-seconds` for one request. A resumed run keeps the original [time limits](../../docs/usage.md#time-limits).

Use `--max-input-tokens`, `--max-output-tokens` and `--max-cost-nanodollars` to change the offline limits. All offline costs are simulated.

## OpenRouter configuration

The next command sends paid requests. Save the [endpoint catalog](https://openrouter.ai/docs/api/api-reference/endpoints/list-endpoints) as `catalog.json`. Check the model, endpoint tag, tool support, reasoning settings and prices. Replace the example settings before starting the run. Set `OPENROUTER_API_KEY` in the environment. The script does not read `.env` files.

```sh
uv run --locked python examples/provider_wiring/run.py \
  --output ../mase-runs/router-check --provider openrouter \
  --catalog catalog.json --model openai/gpt-6-luna --backend openai \
  --max-output-tokens 1024 --max-cost-nanodollars 400000000 --allow-network \
  --wall-limit-seconds 3600 --request-timeout-seconds 300
```

The example sets a budget of USD 0.40. A resumed run keeps the recorded endpoint and price. See [OpenRouter settings](../../docs/model-experiments.md#select-an-openrouter-endpoint) for how MASE calculates reservations.

The function `make_package` in [package.py](package.py) builds an `ExecutionSpec` and calls `prepare_run_request` directly. Most projects can use `experiment(...)`. For multiple runs, see [parallel studies](../../docs/model-experiments.md#plan-replicates).
