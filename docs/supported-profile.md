# Supported configurations

Use CPython 3.13 or 3.14 on macOS or Linux. The repository pins dependency versions in `uv.lock`. Run only [trusted Python projects](security.md).

| Area | Behavior | Limit |
|---|---|---|
| Project code | Python policies, custom actions and scorers run in the same process as MASE. | Each callback has the permissions of the user account. See [security and trust](security.md). |
| Participants | A participant can follow a script, replay actions or use a model. A controlled participant can ask a model to write messages. | Models act through the tools that the project makes available. |
| Scheduling | Each active participant sees its permitted view of the state at the start of the round. | MASE applies actions in the declared order or in an order it shuffles with a seed. |
| Actions | Each participant can propose up to eight actions per round. | Rights, versions and resource limits determine which actions MASE applies. |
| Memory | The project controls how many turns a model keeps. It can also provide private notes and keep messages in a channel. | A context reset leaves shared records intact. See [memory](concepts.md#9-memory). |
| Storage | SQLite holds working state. Separate logs record world events and provider accounting. | `max_evidence_bytes` limits each log. Allow space for the database, indexes and exports. |
| Time | Limits apply to each request, turn and run. | A Python callback can delay a time check until the callback returns. See [time limits](usage.md#time-limits). |

## Study size

A channel with N members can add N names to each member’s view. The total number of names can therefore reach N². Set `show_channel_members=False` to omit the lists while preserving access rights.

A channel for every pair of participants requires N(N−1)/2 channels. For example, 80 participants need 3,160 pair channels. Check the [capacity report](model-experiments.md#check-the-size-of-a-run) and measure a fixture run on the intended computer. A pilot with the selected model can then measure request duration and cost.

## Providers and recovery

| Interface | What to supply | Checks |
|---|---|---|
| OpenAI Responses | `ResolvedTarget`, `PriceSchedule` and `OpenAITransport` | MASE requests an input token count before each model request. The target accepts `gpt-6-luna` and `gpt-5.6-luna`. |
| OpenRouter Responses | A saved endpoint catalog, a profile from `resolve_openrouter` and `OpenRouterTransport` | MASE checks the endpoint, model, capabilities and reported routing. See [endpoint selection](model-experiments.md#select-an-openrouter-endpoint). |
| Multiple providers | One transport per provider | Pass a mapping through `transports`. Single runs can also use `transport_factories`. Close borrowed clients after use. |

For OpenRouter, MASE estimates an upper bound from the request size in UTF-8 bytes plus 64 tokens and 16 tokens per input item. This estimate assumes at most one token per byte and no extra input from the provider. Check these assumptions for the selected endpoint. If reported usage exceeds the reservation, MASE stops sending requests for that run. Other runs in the study must still fit within the shared budget.

A provider can return an incomplete response or leave a charge unknown. MASE keeps unresolved reservations in the [cost totals](usage.md#provider-accounting). Review the [recovery rules](usage.md#unknown-requests) before repeating a request. To resume an interrupted run, keep its original build, dependencies and project sources.

## Prices

The tutorial uses synthetic rates. Before running a model, check the [OpenAI pricing table](https://developers.openai.com/api/docs/pricing) or the selected OpenRouter endpoint catalog. Record the date and source of the rates with the study.

For OpenAI, `PriceSchedule` uses nanodollars per million tokens. Multiply each rate in US dollars per million tokens by 1,000,000,000. Enter the rates for input, cache reads, cache writes and output separately. The supported OpenAI input limit is 272,000 tokens. For OpenRouter, the resolver reads the rates from the saved catalog.

A missing usage field leaves the relevant reservation unresolved. Check reported costs against the account invoice.

## Compatibility

| File or record | Format | Reading and writing |
|---|---|---|
| Execution specification | Schema 3 | `rounds` is required. A specification larger than 1 MiB uses `execution.schedule` events. |
| Working database | Schema 4 | Use the original build to resume a run. |
| World evidence | `mase.world` format 2 | `world.jsonl` can contain `effects.part` events for large changes. |
| Accounting evidence | `mase.accounting` format 2 | `accounting.jsonl` records requests and charges. See [state and evidence](architecture.md#state-and-evidence). |
| Run inputs | Schema 2 | `run.json` includes the attempt for a study of format 2. |
| Status and diagnostics | Schema 2 | Readers also accept schema 1 for `status.json` and `diagnostics/*.json`. |
| Runner checkpoint | Schema 2 | A checkpoint holds the state needed for recovery. |
| Analysis tables | Format 7 | Readers accept formats 1 to 7. Formats through 6 omit the response source in the participant and request tables. Check `tables/manifest.json` before using columns that a format can omit. |
| Study | Format 2 | MASE can read format 1. New runs require format 2. |

For full verification, use the build that made the run. Compare `platform.package_digest` in `run.json` with the installed package digest. For a different build, see [checks of saved runs](analysis.md#load-runs-of-other-builds).
