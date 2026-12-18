# Operations

Use `uv run --locked mase` in the repository. The commands below use `.venv/bin/mase` in the [tutorial project](authoring.md#install-the-example).

## Command guide

For the arguments of a command, run it with `--help`. For example, `.venv/bin/mase inspect --help` lists the options for reading one round.

| Task | Command | What it does |
|---|---|---|
| Check a design | `validate` | Checks the experiment specification. |
| Estimate resource use | `capacity` | Lists the planned work and the limits that could prevent a run. |
| Run a script | `run` | Reads the planned actions from JSON files. |
| Check progress | `status` | Shows the saved result and, while available, the current state of the run. |
| Read a decision | `inspect` | Shows the evidence for a participant or round. Use `--content` to include participant text. |
| Pause and continue | `pause`, `checkpoint`, `resume` | Pause after a round, inspect the saved state, then continue with the same project. |
| End a run | `stop` | Prevents further actions from changing the world. A stopped run cannot resume. |
| Check a saved result | `verify-run`, `verify-study` | Check one run or the attempts in a study. Use [the complete study check](#verify-a-study) before analysis. |
| Check a particular record | `verify`, `verify-accounting`, `verify-sources` | Check the world log, the provider charges or the saved source files. |
| Check evidence with a different build | `verify-evidence` | Checks the saved logs without replaying the world. See [verification levels](analysis.md#load-runs-of-other-builds). |
| Investigate a request | `dispatch`, `reconcile-response` | Inspect the request or record a response already obtained from the provider. |
| Compare conditions | `compare` | Lists the settings that differ between runs or studies. |
| Read the results | `view`, `reasoning` | Create an HTML page or read the reasoning that the provider returned. |
| Recreate files | `tables`, `transcripts` | Write tables or transcripts from verified logs. |
| Copy evidence | `export`, `export-run` | Copy one log or a run with its project sources. |
| Remove working files | `delete` | Removes the working state after verification. See [export and clean up](#export-and-clean-up). |

## Run folders

Each run writes one folder. Use a new folder for each run. MASE refuses an existing one.

| Path | Content |
|---|---|
| `README.md` | A short description of the run. |
| `run.json` | The specification, settings, source digests and MASE build. This file stays fixed throughout the run. |
| `status.json` | How the run ended. |
| `evidence/world.jsonl`, `evidence/accounting.jsonl` | The verified logs. |
| `tables/`, `transcripts/`, `results/` | Analysis tables and document diffs, readable transcripts, and the score. `transcripts/` is absent when the run declares `transcripts=False`. |
| `sources/` | Project sources, for a standalone run or an exported run. Study runs share them in the study folder. |
| `diagnostics/` | Error types and code locations of a failure, without messages. |
| `checksums.sha256` | Checksums of all the files above. |
| `.state/` | Working state while a run can still continue. |

The file `status.json` reports the execution outcome, world evidence, provider accounting and analysis separately. A failed run can still have valid evidence.

### Transcripts

A [transcript](analysis.md#transcripts-and-document-diffs) shows what one participant received and did. To save space, set `experiment(..., transcripts=False)`. MASE records this setting in `run.json`. The verified logs contain the information needed to write transcripts later.

```sh
mase transcripts RUN_DIRECTORY
```

The command verifies the run, writes `transcripts/`, and writes a new `checksums.sha256`. `verify-run` then also checks the written transcripts. To analyze requests without transcript files, use [`iter_requests`](analysis.md#stream-model-requests).

### Provider reasoning

Use `mase reasoning` to read the reasoning that the provider returned.

```sh
mase reasoning RUN_DIRECTORY
```

The command verifies the evidence and prints one JSON Lines record per dispatch. Use `--markdown` for a readable report and `--participant NAME` for one participant. See [provider reasoning](analysis.md#read-provider-reasoning) for the fields and Python interface.

### Evidence storage

Each evidence log has a capacity. `Limits.max_evidence_bytes` sets it in bytes. The default, `None`, gives each of the two logs half of the free disk space of the run folder's file system, less 10%. MASE measures the space once, when the run starts, and records the result in `run.json` under `resolved.evidence_capacity_bytes`. A resumed run keeps that capacity.

The working database in `.state/` also uses disk space. Use the [capacity report](model-experiments.md#check-the-size-of-a-run) with an offline run to estimate storage needs. See [cleanup](#export-and-clean-up) for when MASE removes the working state.

Before each round, MASE checks the free space for the next round and the export. It allows twice the largest previous round’s growth, with a minimum of 64 MiB, plus twice the saved evidence size. Insufficient space or a full log stops the run with `storage_exhausted`. Each log reserves space for its closing events.

## Time limits

Choose time limits before starting the run. The shortest remaining limit applies to each request.

| Setting | Scope | Default (seconds) |
|---|---|---|
| `Limits.wall_limit_seconds` | All rounds of the run, including the waits for models. | 60 |
| `RunSettings.turn_timeout_seconds` | One model turn, including its reads and retries. | 600 |
| `ResolvedTarget.timeout_seconds` | One HTTP request. | Set the timeout for OpenAI. The default for `resolve_openrouter` is 400 seconds. |

The default run limit is 60 seconds. This example allows 3,600 seconds for the run and 600 seconds per turn.

```python
from mase import Limits, RunSettings

limits = Limits(wall_limit_seconds=3600)
settings = RunSettings(turn_timeout_seconds=600, provider_retries=3)
```

Pass both objects to `experiment(..., limits=limits, settings=settings)`. Set the request timeout separately on the provider target. The lower-level API takes `limits` on `ExecutionSpec` and `settings` on `prepare_run_request`.

The earliest deadline for the request, turn or run determines how long MASE can wait. MASE sometimes has to wait for other requests to finish or for the provider to accept another request. If the turn or run expires first, MASE leaves the request unsent.

The run limit counts time spent on rounds. MASE excludes copying the project files, setup, export and analysis. Set `wall_limit_seconds` for the entire run. A pause preserves the time left in `status.json` under `remaining_seconds`. A Python callback can delay the next time check.

Raising time limits does not raise call, token, money, or size limits.

## Pause and resume

Set `resumable=True` in `experiment(...)` or `prepare_run_request`. Each scripted policy, controller and completion rule must support checkpoints.

- If the callback keeps no state between calls, use `StatelessPolicy`, `StatelessController` or `StatelessCompletion`.
- If the callback keeps state, implement `checkpoint_state()` and `restore_checkpoint(checkpoint)`. Check that a new instance restores the saved state.

For a project that decides when to pause, pass `pause_when=callback` to `run_application_async`. Before starting the next round, MASE passes the number of the completed round to the callback. Return `True` to pause. Supply the callback again when resuming.

To pause after a particular round, pass `pause_after_round` to `run_application_async`. To request a pause from another terminal, use `mase pause`.

```sh
.venv/bin/mase pause runs/experiment
.venv/bin/mase checkpoint runs/experiment
```

Resume with `resume_application_async(request, directory, transport=...)`. Supply the same request and the same sources. MASE refuses a resume if the inputs differ. The [provider example](../examples/provider_wiring/README.md) pauses and resumes in separate processes.

To check recovery, compare the actions before and after the pause. Confirm that MASE applied each action once.

### Time after a stop

- A planned pause preserves the remaining time.
- After a crash, elapsed time includes the time since the last checkpoint, even while the process was stopped.
- If the clock moved backward, wait until it passes the checkpoint time before resuming.
- When time has expired, resuming exports the evidence and ends the run with `failed` and `wall_limit`. An unanswered request keeps its reservation. The [unknown request setting](#unknown-requests) applies only when a turn can continue.

### Funding failures

If a custom transport withholds a request before sending any bytes, it can raise `TransportFailure` with `TransportFailureReason.BUDGET_PAUSED`. MASE cancels the reservation with reason `budget_paused`. A resumable run suspends with `BudgetPaused`. The withheld request uses none of the provider retry allowance. If any bytes might have left the transport, preserve the reservation and report an [unknown outcome](#unknown-requests).

HTTP 402 can indicate insufficient funds. OpenRouter also uses HTTP 403 when a key reaches its spending limit. A resumable run suspends with `ProviderAccountUnavailable`. The decision stays open and the round applies no actions. Without recovery support, a funding failure stops the run with `provider_account`.

After funding becomes available, resume the run. MASE repeats the interrupted round, reuses complete responses and sends the refused requests again. An OpenRouter HTTP 402 response with `openrouter_in_flight_budget` signals a temporary wait. MASE follows `Retry-After` and retries automatically.

### Resume from the command line

Install the project as an importable Python package. Supply a function that recreates the original request without arguments. Give each provider a function that returns an asynchronous context manager. For a study, use [`study.resume`](analysis.md#studies-and-attempts) to restore the assignment and shared project files.

```sh
.venv/bin/mase resume runs/experiment --factory experiment:request --transport-factory openai=experiment:transport --allow-network
```

## Retries

Each setting in `RunSettings` covers a different reason to repeat a request.

| Setting | Default | When MASE sends the request again |
|---|---|---|
| `provider_retries` | `3` | MASE can repeat a failed count request or a connection attempt that sent no bytes. It can also retry HTTP 500, 502, 503 or 504. A complete response with an `error` object or status `failed` or `cancelled` qualifies too. |
| `unknown_retries` | `0` | A sent request has an unknown outcome, for example after a timeout, while the turn runs. The unknown request keeps its cost reservation, so each retry can add a charge. |
| `answer_retries` | `None` | A controlled participant returned text that failed the format or the controller’s check. A model can also reach the end of its turn without a [required write](concepts.md#12-ending-scoring-and-evidence). The default uses `provider_retries`. |
| `empty_response_retries` | `0` | A model's first response holds neither a call nor text while the model can act. See [responses without output](concepts.md#8-model-participants). |

An HTTP 429 response can ask MASE to wait. Some HTTP 402 responses also ask MASE to wait until other requests finish. MASE observes `Retry-After` and tries again within the time and budget limits. These attempts leave the retry allowance unchanged. Each attempt has a row in `dispatches.csv`. The run’s `README.md` reports how many requests MASE repeated.

## Unknown requests

If a run stops while a provider request has no response yet, MASE cannot know whether the model answered or what it cost. The request is unknown. MASE keeps the declared cost reservation and does not send the request again automatically. While a turn runs, `RunSettings(unknown_retries=N)` sends it again up to N times. See [retries](#retries).

MASE blocks recovery by default when the outcome of a request is unknown. Inspect the request first.

```sh
.venv/bin/mase dispatch runs/experiment --dispatch-id DISPATCH_ID
```

If the protocol permits skipping the request, use `unknown_on_resume="skip"` in Python or `--unknown skip` on the command line. The turn ends with an unknown outcome. MASE keeps actions from completed steps.

## Stop

```sh
.venv/bin/mase stop runs/experiment
```

After `mase stop`, pending proposals cannot change the world. MASE saves available responses to requests already sent. A stopped run cannot resume.

## Verify a study

Run the following command on the study folder that contains `study.json`. It reads the saved records without creating files.

```sh
.venv/bin/mase verify-study studies/approval --complete
```

Use `--complete` to require an accepted result for every planned or recorded replicate. A replicate that never started still needs a result. An empty study, a missing run or an unfinished attempt also fails this check.

If the log records a replacement for an attempt that stopped without a status, `replaced_pending_runs` lists the interrupted attempt. The replacement can satisfy the plan. Missing evidence from a started run still fails the check. Without a saved plan, MASE can check only the replicates in the log.

Omit `--complete` to inspect an interrupted study. A run folder missing from the attempt log fails either check.

Save `log_sha256` separately when the study ends. Pass it to `--log-sha256` when checking a copy. Removing a run and its last log entry together can leave an internally consistent study. Compare the results with the original plan.

In Python, call `Study.read(path)` to read an existing study. Use `Study.open(path)` when creating a study is appropriate.

## Inspect and verify

```sh
.venv/bin/mase status runs/experiment
.venv/bin/mase inspect runs/experiment --participant PARTICIPANT_ID --round 0 --content
.venv/bin/mase verify-run runs/experiment
```

- `status` shows `status.json` and, while the working state exists, the `working` part. For a resumable run, `working.runner` is `paused`, `suspended`, or `blocked` while the run waits for resume.
- `inspect` without `--content` hides participant text.
- `verify-run` checks the checksums, the sources, both logs, the saved tables and score, and the transcripts and document diffs. It builds each request again from the complete decisions. For an interrupted turn, it checks the structure of the requests that it cannot build again. It requires the MASE build that made the run. Another build raises `platform_mismatch` with the recorded version. Keep the wheel that produced each study.
- `verify-evidence` runs the checks that do not need the build that made the run. See [runs of other builds](analysis.md#load-runs-of-other-builds).
- `compare` lists the design fields that differ between runs or the runs of a study. See [compare run designs](analysis.md#compare-run-designs).
- `transcripts` writes the transcripts of a run that declared `transcripts=False`. See [transcripts](#transcripts).
- `view` writes a page that shows a verified run. See [view a run](analysis.md#view-a-run).

If `score_present` is false, `score_matches_inputs` is null. A match means the saved score refers to the verified inputs and cites existing events. MASE does not recalculate the measure.

### Identify the exact build

- The `sources` field identifies the project files that MASE saved. A study shares files with identical digests across runs. A matching digest confirms the saved contents. It cannot prove which code Python loaded.
- If the project has a Git commit, `project.git.commit` records its identifier. The flag `uncommitted` is true when a saved file differs from that commit or is absent from it. Files outside the saved set do not affect this flag. In a Git repository, a Git error prevents the run from starting.
- `platform` holds the MASE `version`, the `package_digest` of the installed MASE source, the Python version, and the versions of the main dependencies.
- Keep a copy of the exact source or wheel that produced the run. Record the Git commit with `git rev-parse HEAD`. A local edit under `src/mase/` can change the package digest even when the version stays the same.

Keep the original source and dependency versions. To check the installed build, run this command in the project folder.

```sh
.venv/bin/python -c 'from mase.run_manifest import installed_platform; print(installed_platform().package_digest)'
```

Compare the output with `platform.package_digest` in `run.json`. To inspect a run with a different build, follow [the evidence checks](analysis.md#load-runs-of-other-builds).

## Parallel turns

For multiple runs, [set the study and request limits](model-experiments.md#set-each-limit-once).

Use one `RequestPool` per account. Set `RunSettings.max_concurrent_requests` if a single transport needs its own limit. Network studies using `run_many` need a finite limit. In a single run without a limit, all model turns in a round can send requests at once.

Runs using the same transport must agree on `max_concurrent_requests` and `rate_limit` while they overlap. The client keeps its remaining rate allowance between runs. If a request needs more tokens than a full minute permits, MASE records `token_rate_limit`. If this prevents all model requests, the run fails.

After an HTTP 429 response, MASE reduces the request rate.

- MASE halves the concurrency limit, with a minimum of one request. It waits for the time in `Retry-After`, up to 60 seconds. Without that header, it waits one second and doubles the wait for each subsequent 429, up to 60 seconds.
- After 20 successful responses, MASE raises the limit by a quarter of the original limit, rounded down, with a minimum increase of one request. It stops at the original limit. A new 429 resets the count. Other errors leave it unchanged.
- The turn sends the request again. A 429 answer uses none of the [retries](#retries). The time limit of the turn and the budget limit these repeated requests.

If the provider publishes rate limits, set them before starting the run.

```python
from mase import RateLimit, RunSettings

settings = RunSettings(rate_limit=RateLimit(requests_per_minute=500, tokens_per_minute=2_000_000))
```

Waiting for a slot preserves the request bytes. The field `resolved.request_pools` in `run.json` records shared limits. The field `resolved.request_timeout_seconds` gives each participant’s shortest configured time limit. A request can have less time near a deadline. The `pacing` section of `status.json` gives the number of 429 responses, longest pause and lowest concurrency limit. Look for `http_429` in the `reason` column of `dispatches.csv`.

Each 429 attempt keeps its cost reservation until its usage is known (see [provider accounting](#provider-accounting)), so many 429 answers use budget. OpenRouter charges a request when it finishes, so the account's spending can grow while many requests wait for a response. Keep the provider's spending limit above the run's total budget.

### Several routes on one account

When several transports use one account, give each transport the same `RequestPool`. The pool limits the total number of requests that can await responses. Each transport can also have a lower limit. MASE waits until both limits allow the request. If the turn ends first, the request expires. Cancelling a waiting request removes it from the queue.

```python
import asyncio
from mase import OpenRouterTransport, RequestPool, run_application_async

async def run_pair(key, request_a, path_a, request_b, path_b):
    pool = RequestPool(max_concurrent_requests=48, requests_per_minute=900)
    async with (
        OpenRouterTransport(key, request_pool=pool) as first,
        OpenRouterTransport(key, request_pool=pool) as second,
    ):
        return await asyncio.gather(
            run_application_async(request_a, path_a, transport=first, allow_network=True),
            run_application_async(request_b, path_b, transport=second, allow_network=True),
            return_exceptions=True,
        )
```

Check each result for an exception and read the status of each run. The example allows up to 48 requests to await responses across both transports. It spaces the start times evenly at 900 requests per minute, including retries.

When OpenRouter reports HTTP 429 with `openrouter_admission_control`, MASE pauses all transports that share the pool. Other HTTP 429 responses pause only the affected transport. For a pause across the account, MASE waits one second if the response omits a numeric `Retry-After` value. The maximum wait for this pause is 60 seconds.

The pool covers one event loop in one process. The limit applies to both token counts and requests for model responses. Other processes and direct calls to a transport need separate controls. Use the pool’s counters to measure usage.

| Counter | Meaning |
|---|---|
| `pool.started` | How many requests started |
| `pool.in_flight` | How many requests still await a response |
| `pool.peak` | The largest number of concurrent requests |
| `pool.throttles` | How often the provider asked the whole pool to wait |

Keep a separate spending limit for the study.

A connection can fail to close after MASE receives a complete response. In that case, MASE keeps the response, checks it and increments `transport.response_cleanup_failures`. An incomplete response still counts as a failure.

## Provider accounting

A dispatch records one attempt to obtain a model response. Each retry creates another dispatch. A cancelled attempt can end before MASE sends the request. MASE calculates the reservation from the input size, output limit and stored prices.

If the reservation exceeds the available budget, MASE can refuse the request. When outstanding reservations use the shared budget, the next request waits for the reported usage. See [budgets](model-experiments.md#set-budgets-and-estimate-cost).

MASE uses reported costs or calculates charges from the usage report and saved prices. If usage or cost exceeds the reservation, the affected run stops with `usage_overrun`. See [shared spending limits](model-experiments.md#spending-and-recovery) for queued requests.

If the provider reports fewer input tokens than it counted before the request, MASE uses the lower count to calculate the cost. The request has reason `count_mismatch` in `dispatches.csv`.

`SharedBudget.max_preflights=None` uses its `max_calls` as the count-request limit. With an explicit zero, MASE sends no count request to the provider. Each new count attempt uses the allowance, including a failed count. A model request that MASE sends again with a known count uses no additional count request. The participant count allowance equals its `max_calls`. See the [supported profile](supported-profile.md#providers-and-recovery) for provider-specific counting rules.

For HTTP 401, 402 or 403, MASE records a zero charge and excludes the request from the budget. A provider might charge for a request that returned HTTP 429 or a server error. MASE keeps the reservation until it receives usage or billing information. A missing usage category also leaves the cost unresolved.

The field `cost_nanodollars` includes simulated amounts and reservations. Use the `costs` section of `mase verify-run` or the separate columns in `runs.csv` to distinguish the following amounts.

| Field | What it measures |
|---|---|
| `simulated_nanodollars` | The amount calculated for fixture responses, including any simulated reservations. |
| `known_charges_nanodollars` | The amount MASE can calculate for requests sent to providers. |
| `pending_charges_nanodollars` | The amount set aside for provider requests whose charges remain unknown. |

A blank or null amount means MASE cannot determine it. A zero is a known value. Check `response_source` in `participants.csv` and `dispatches.csv` to identify which replies came from a fixture.

Suppose a run sends 100 requests. The provider reports usage for 98 requests with known charges of USD 1.20. One request times out and another returns HTTP 429. Each has a reservation of USD 0.05.

In `status.json`, `cost_nanodollars` is 1,300,000,000 (USD 1.30). The field `unresolved_accounting` is 2 and `unresolved_cost_nanodollars` is 100,000,000 (USD 0.10). Report the known charges and outstanding reservations separately.

Use `reconcile-response` to record a response obtained after a failure.

```sh
.venv/bin/mase reconcile-response runs/experiment --dispatch-id DISPATCH_ID --response response.json --request-id REQUEST_ID
.venv/bin/mase export runs/experiment --accounting-only --output accounting-later.jsonl
.venv/bin/mase verify-run runs/experiment --accounting accounting-later.jsonl
```

Reconciliation sends no request and preserves known values. For missing usage, add `--usage usage.json --usage-evidence "DESCRIPTION"`. MASE checks the figures against known values. The operator must verify their source.

A later accounting file can differ from the inputs of saved tables and scores. `verify-run --accounting` reports that difference. The saved score stays unchanged. To score the run again, see [score a study again](analysis.md#score-a-study-again).

## Export and clean up

```sh
.venv/bin/mase export-run runs/experiment --output archive/experiment
.venv/bin/mase delete runs/experiment
```

Save exports outside the original run folder. Adding files there invalidates its checksums. `export-run` copies the verified run with its project sources into a new folder and leaves out `.state`. If the copy fails, the partial folder stays for inspection. Use a new destination to retry.

MASE removes `.state` after a successful, verified run with no unresolved cost unless `keep_state=True`. Paused, failed and unresolved runs keep it. The `delete` command verifies the evidence before removing recognized working files.

## Command-line runs from JSON

To run a JSON specification with fixed action lists, start in the MASE repository root.

```sh
mkdir -p ../mase-runs
.venv/bin/mase validate examples/neutral_world/spec.json
.venv/bin/mase run examples/neutral_world/spec.json --policies examples/neutral_world/policies.json --output ../mase-runs/neutral
```

Research projects normally use the Python interface.
