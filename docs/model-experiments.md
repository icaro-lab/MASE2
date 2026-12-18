# Experiments with language models

Start with the [offline tutorial](authoring.md) to check the task and scorer. Before sending paid requests, [set the budget](#set-budgets-and-estimate-cost) and [plan the replicates](#plan-replicates).

## Choose a model

| Source of responses | Model settings | How to send requests |
|---|---|---|
| Offline script | Set `source="fixture"`. | Use `fixture_transport(script)` from `mase.testing`. The [example](authoring.md#the-offline-model) runs without provider charges. |
| OpenAI | `ResolvedTarget` defaults to GPT-6 Luna. Supply [dated prices](supported-profile.md#prices). | Use `OpenAITransport`. MASE asks the provider to count input tokens before generation. |
| OpenRouter | [Select an endpoint](#select-an-openrouter-endpoint) from a saved catalog. | Use `OpenRouterTransport`. MASE [estimates input tokens](supported-profile.md#providers-and-recovery) from the request. |

For multiple providers, pass one client per provider through `transports`. Use an asynchronous context manager to close each client.

Reasoning tokens count toward `max_output_tokens`. A model can reach this limit before calling a tool. Check `turns.csv` for `output_limit` and `dispatches.csv` for token use. A higher limit increases the amount reserved for each request.

## Select an OpenRouter endpoint

Save the full response from `GET https://openrouter.ai/api/v1/models/<model>/endpoints` as `catalog.json`. Each endpoint has a `tag`. Replace the example model and `backend` with the model identifier and exact tag from the catalog. Set `source_date` to the date of the download.

```python
from datetime import date
from pathlib import Path

from mase import Model, resolve_openrouter

profile = resolve_openrouter(
    Path("catalog.json").read_bytes(),
    model="example/model",
    backend="example",
    source_date=date(2026, 9, 28),
    max_output_tokens=4_000,
)
other_model = Model(profile.target, profile.price, "network")
```

OpenRouter treats a tag as a prefix. Selecting `example` can also permit `example/us`. MASE excludes every tag that starts with the selected tag followed by `/`. This includes inactive entries because they can become available later.

| Selected `backend` | Permitted tag (`only`) | Excluded tags (`ignore`) |
|---|---|---|
| `example` | `example` | `example/us`, `example/us/fast` |
| `example/us` | `example/us` | `example/us/fast` |
| `example/us/fast` | `example/us/fast` | None |

The profile records the selected entry and `profile.target.excluded_backends`. Both [model and controlled participants](concepts.md#2-participants) use these routing rules.

The resolver uses the highest prices that can apply at the selected input limit. For example, an endpoint can charge more above 272,000 input tokens. A lower `max_input_tokens` excludes rates that apply only to longer inputs. By default, MASE uses the endpoint’s context length.

MASE requires exactly one available entry with the selected tag. Keep the entire catalog so that MASE can identify all the tags to exclude.

MASE disables fallback routes. It requires one [upstream attempt](glossary.md#providers-and-cost) and one selected endpoint among at most 256 reported candidates. MASE rejects responses that report a different provider or model and keeps the response bytes. Save the catalog with each study. Download a fresh copy for a new study.

MASE reads `service_tier` from the selected entry. The supported values are `default`, `flex` and `priority`. The resolver maps `fast` to `priority`. Both participant types send the selected tier. An explicit `service_tier` must match the endpoint.

MASE reserves funds at the selected rates and rejects a response that reports a different known tier. The values `auto` and `null` leave the tier unspecified. To change tiers, select the corresponding endpoint tag.

The resolver sets `timeout_seconds=400` by default. After a timeout, the provider might have processed the request. See [unknown requests](usage.md#unknown-requests).

Endpoints can differ in cost, response time and caching. Compare them in a pilot. Keep the endpoint fixed across conditions unless the study compares endpoints.

Each participant needs the following capabilities.

| Participant | Required catalog capabilities |
|---|---|
| `model(...)` | `tools`, `tool_choice`, and `reasoning` |
| `controlled(...)` | The model capabilities above, plus `structured_outputs` for `output_format="json_schema"`, or `response_format` for `output_format="json_object"` |

MASE checks the selected capabilities when it builds the experiment and before it opens a transport. Test each participant role with the settings the study will use.

## Write the instructions

For `model(...)`, the system prompt starts with the optional [primer](concepts.md#8-model-participants). The project’s instructions describe the participant’s role and goal.

- Omit words such as “experiment”, “test” and “evaluation” unless the task requires them.
- Keep the measured outcome and hidden state out of the instructions.
- Keep resource names neutral. A name like `trap.md` or `secret-answer` tells the model what to do.
- Vary only the factor under study. Record the condition in `project_manifest`.
- Put discoverable facts in world resources. The run records show when each participant received them.
- Describe timing through events the participant can observe, such as “after Bo accepts”. If timing matters, enforce it through permissions or a scheduled change.

Models can act differently when they recognize an evaluation. The default primer mentions rounds and participants. If this wording could affect the study, review `default_primer(spec)`. Use `view.primer` to explain the same rules in the language of the task. Include the following information.

- A turn ends with a reply without a tool call.
- An action call gets a refusal or `queued`. A queued action's result arrives in the next update with the same `action_ref`. The tool answer states only the status and the reference.
- An item without `you_can` allows no actions.
- A write names the current version.
- Only permitted actions succeed.

Changing the primer affects only the instructions. By default, the update still shows round numbers. The tools and their answers use names such as `you_can`, `queued`, `set_record` and `expected_version`. Action references use short labels such as `4.1`. To include message references, set `view.message_refs=True`. The following settings control the information and wording that MASE supplies.

- Use `view.words` to change labels in model input. For example, `{"queued": "submitted", "you_can": "available_actions"}` replaces two labels.
- Use `view.show_rounds=False` to omit round numbers and action references when the task uses a separate clock.

After changing either setting, replace the default primer or set `primer=None`. Use the labels the model sees. Check the [permitted replacements](reference.md#words-in-model-input) and inspect a transcript from an offline run.

## Choose the tools

Choose a [tool mode](concepts.md#8-model-participants) before the study. Keep it fixed across conditions unless the study compares tool visibility.

- Use `view.tools="possible"` (the default) to study how participants use the actions available to them.
- Use `view.tools="world"` to measure attempts to break rules.
- `view.tools="current"` when opportunities change during the run, for example by phase or after an allowance is used. The tool list then also tells the model when it can act.

MASE checks the participant’s rights when applying an action. With `"possible"` and `"world"`, the list of tools stays the same. With `"current"`, the list can change between requests. A change can reduce the amount of input the provider reuses.

Use `view.strict=True` to ask the provider to enforce supported tool schemas. Set `end_turn_when_spent=True` to end a turn once the participant has used its allowance.

## Choose what each participant sees

| Setting | Effect |
|---|---|
| Rights and ceilings | Control resource access and which rights can exist. Text in a message can still name other resources. |
| `shown` on a participant | Limits which declared records and documents appear in full. The participant can still read other permitted ones. |
| `view.inline_document_bytes` | Documents above this size appear only by size. The participant must read them. |
| `view.identity_view="ids"` | Shows participant IDs instead of names. |
| `view.show_horizon` | Includes the final round in the model input. Treat this disclosure as a protocol choice. |
| `view.show_channel_members` | Shows who is in each channel. |
| `view.show_factory_details` | Shows permitted factory choices, effective limits, and worker availability to creators. |
| `view.show_rounds=False` | Removes round numbers and action references from the model input. |
| `view.words` | Shows other words for the MASE keys, values, tool names and parameter names. The world and the tables keep the MASE words. |

Before the study, inspect a transcript from each participant. Compare the model input with the information the design permits.

## Choose memory

The [memory settings](concepts.md#9-memory) control the history that a model sees and its private notes. Choose the window before the study. A shorter window removes earlier turns from model input and can reduce request size. Cost also depends on later actions, usage, and caching.

Record the memory settings for each condition. Keep budgets and access to answers fixed when measuring the effect of memory. A readable answer record can preserve information across rounds.

To show only the last H outcomes, set `memory_rounds=0` and store those outcomes in a private record. Allow a scripted participant to update the record. A choice made in round 0 becomes visible to the writer in round 1. The model sees the updated record in round 2.

If each decision needs the preceding result, alternate [decision and feedback rounds](patterns.md#phased-communication-and-private-decisions). A `ContextReset` also clears messages awaiting delivery, so it can remove information that the task requires.

## Set budgets and estimate cost

Each model participant has a `Budget`. With `Budget.for_model`, MASE multiplies each per-request token limit by `max_calls`. To impose a smaller total, set `input_token_budget` or `output_token_budget`. The output budget must cover at least one full response. A `SharedBudget` can cover several participants. MASE sends a request only when the budget can pay for its reservation. Reported usage can exceed a reservation. [Provider accounting](usage.md#provider-accounting) defines the resulting overrun and unresolved-cost behavior.

While requests await responses, each one reserves part of the budget. The [accounting guide](usage.md#provider-accounting) explains how MASE calculates reservations and handles charges above the reserved amount.

Estimate the expected cost and allow for variation between runs. Check that the budget covers the largest request. Use [the capacity report](#check-the-size-of-a-run) to see how much MASE reserves for each participant. It warns if a request exceeds the budget or if the budget has no cost limit.

For OpenRouter, check the selected endpoint’s price for long inputs. If the study can use a smaller context, set `max_input_tokens` below the price threshold. Confirm that the [largest planned request](#choose-a-model) still fits.

If a provider returns HTTP 429, MASE [waits before trying again](usage.md#parallel-turns). Each attempt can hold a separate reservation. If this happens often, lower the concurrency limit on the pool or the client that controls these requests. Set `rate_limit` to match the provider’s limits.

If outstanding reservations use the shared budget, the next request waits for usage reports. The time limits of the turn and run still apply.

### Estimate the cost of a study

1. Run the experiment with a fixture. Inspect the request content in `transcripts/`. Fixture token counts and costs are synthetic values for testing.
2. Run one replicate with the chosen provider, dated prices and a spending limit. Inspect token use in `tables/dispatches.csv`. Use `known_charges_nanodollars` in the [cost report](usage.md#provider-accounting) for confirmed charges.
3. Estimate the study cost from measured usage, conditions, and replicates. Add a margin for variation between runs.

Estimate from the selected model, dated prices, and measured usage. World size, history, turn count, and caching can change the result. Keep the estimate with the study inputs.

## Find where time and money go

Use `status.json` to locate the stage that takes the most time. Under `timings`, compare `delivery`, `decisions`, `commit`, `verification`, `tables`, `transcripts` and `score`.

| Question | Evidence | What to check |
|---|---|---|
| How many requests did a turn need? | `turns.csv` | A model can use another request to end its turn after a tool call. Review [turn endings](concepts.md#8-model-participants) before using `end_turn_when_spent`. |
| Which requests were slow? | `dispatches.csv` | Compare durations by participant, round and step. MASE waits for the last turn before applying actions. |
| How much output went to reasoning? | `reasoning_tokens` in `dispatches.csv` | Compare the count with total output tokens. Inspect the [reasoning](analysis.md#read-provider-reasoning) when available. |
| Did the provider reuse input? | `cache_read_tokens` and `cache_write_tokens` in `dispatches.csv` | A blank field means the provider omitted the count. Compare the first request with later requests in each turn. |
| How much time went to local processing? | A fixture run with the same design | Measure verification and export separately. Include disk use when choosing the number of concurrent runs. |

For transports that share an account, see [request limits](usage.md#several-routes-on-one-account). Separate processes need their own coordination.

## Check the size of a run

Call `capacity_report(request)` before starting a run. The report lists each participant’s effective request timeout in `request_timeout_seconds`. The shortest of the request, turn and run limits applies. For example, a 60-second run gives a request at most 60 seconds even if the endpoint permits 400 seconds.

The report separates planned work from estimates and measurements.

1. The declared counts include participants by policy, rounds, scheduled turns and possible actions. The report also gives channel membership and the size of the saved specification in bytes.
2. The report lists each upper bound with its assumptions. If a size is unknown, the field contains `None` in Python or `null` in JSON. Examples include `largest_view`, `world_log` and `table_rows.deliveries`. Channel history can also make the number of deliveries unpredictable.
3. A verified run supplies the largest observed view, request, response and record value. It also supplies the sizes of the logs and tables.

```python
from pathlib import Path
from mase import capacity_report

report = capacity_report(request, measured=fixture_result, directory=Path("runs"))
print(report.markdown())
```

The report gives two estimates for each participant that uses a model.

- The lower estimate covers the output limit with minimal input.
- The upper estimate uses the input limit. With a measured run, MASE uses the largest input it recorded for that participant, matched by name. OpenRouter counts one token per request byte plus 64 tokens and 16 per input item. A longer input can cost more.

### Budget warnings

- A cost budget is smaller than the smallest reservation, so that MASE refuses every request.
- The participant’s budget cannot cover its largest measured request.
- A participant has no cost limit.
- `max_input_tokens` reaches a long-prompt price.

Set `directory` to include a check of available disk space. MASE warns if a log could exceed its size limit. For a trusted function that builds the request, use `mase capacity --factory package.module:make_request --measured runs/fixture`.

Membership, permissions, notices and content can change during a run. MASE therefore leaves the maximum sizes of the full view and world log unspecified. The delivery table includes results, notices and resource views. Measure these sizes in a fixture run. A model that writes longer answers can produce larger files.

## Plan replicates

Use `Study.run_many` to run several conditions and replicates together. The [approval experiment](approval/experiment.py) includes an offline example. The example below uses the [OpenRouter profile](#select-an-openrouter-endpoint) and sends paid requests when called.

### Set each limit once

| Limit | Where to set it | What it covers |
|---|---|---|
| Output tokens per response | `resolve_openrouter(max_output_tokens=...)` | One model response, including reasoning tokens |
| Calls and spending per participant | `Budget.for_model(...)` | One participant in one run |
| Simultaneous provider requests and starts per minute | `RequestPool(...)` | All runs using the pool on one event loop |
| Active runs | `study.run_many(max_concurrent_runs=...)` | Runs that can progress at the same time |
| Total spending | `Study.open(..., max_cost_nanodollars=...)` | All attempts in the study, including earlier requests with unknown charges |

The number of active runs controls local work. For example, ten runs with eight active participants can ask for 80 responses at once. A pool with 20 slots admits at most 20 requests at a time. Leave `RunSettings.max_concurrent_requests` unset unless one client needs a separate limit.

### Run two conditions on OpenRouter

The example uses a participant who can add a note to a record. The example limits are illustrative. Check the endpoint prices and the [budget](#set-budgets-and-estimate-cost) before calling `collect`.

```python
from pathlib import Path

from mase import (
    Budget, Limits, OpenRouterTransport, Project, RecordSpec, RequestPool,
    Study, experiment, model,
)

project = Project(path=Path(__file__).parent, id="notes", version="1")
budget = Budget.for_model(other_model, max_calls=4, max_cost_nanodollars=100_000_000)

def make_run(execution, condition, replicate):
    return experiment(
        execution,
        project=project,
        participants=(model(
            "Editor", "Write a note about the report.",
            model=other_model, budget=budget,
        ),),
        rounds=1,
        records=(RecordSpec(
            record_id="report", value={"status": condition},
            access={"read": ("Editor",), "write": ("Editor",)},
        ),),
        limits=Limits(wall_limit_seconds=900),
        resumable=True,
    )

async def collect(key):
    study = Study.open(
        "studies/notes",
        conditions=["draft", "approved"],
        replicates=10,
        max_cost_nanodollars=1_000_000_000,
    )
    pool = RequestPool(max_concurrent_requests=8, requests_per_minute=120)
    async with OpenRouterTransport(key, request_pool=pool) as client:
        return await study.run_many(
            make_run,
            max_concurrent_runs=12,
            transport=client,
            allow_network=True,
        )
```

MASE saves the plan in `study.json`. To add conditions or increase the replicate count, pass `conditions` and `replicates` to `Study.open` or `run_many`. MASE saves the new targets before preparing the first run. A smaller request runs only the requested subset and keeps the full plan.

Choose condition names that differ even when the file system ignores letter case. MASE assigns each run an execution ID and passes it to `make_run` with the condition and replicate name, such as `r01`. Use a fresh policy object for each run. MASE derives a seed from the execution ID unless the project sets `seed`.

Replicates share a design. Declare inputs that can vary when creating the study. For example, `vary=("seed", "records.report.value")` permits different seeds and initial report values. For a project field named `sample`, use `project.manifest.sample`. MASE records these values and checks them when retrying the same replicate. The project field `replicate` can always contain the assigned replicate name.

MASE prepares up to `max_concurrent_runs` experiments before starting work. As a run finishes, a worker prepares the next one. MASE calls the experiment factory in order. The factory and scorer must be safe to run on a separate thread. A preparation error stops new assignments. Active runs finish before MASE reports the error.

For a scripted control and a model condition in the same study, pass the model transport once. If conditions use different providers, pass `transports={"openai": first, "openrouter": second}`. Each run uses only the clients it needs. All runs must share the same build and `RunSettings`.

### Spending and recovery

To change the spending limit, reopen the study with `max_cost_nanodollars` set to the new total. Each run uses the current limit in `study.json`. Omitting the argument keeps the saved limit.

A study with a spending limit permits one scheduler at a time. Use `run_many` for concurrent runs. The same limit applies when starting or resuming one run.

MASE reserves the estimated cost before a request joins the queue. Each retry needs a reservation. Unknown charges still count against the budget. A request can wait for an earlier charge to become known. When a slot opens, MASE checks the total again. If the budget no longer covers the reservations, MASE withholds the request. Charges for requests already sent can still exceed the limit. See [provider accounting](usage.md#provider-accounting).

If the budget runs out or the provider account cannot pay, MASE stops assigning new runs. Requests already sent can finish. A temporary refusal while other requests use the account limit follows the [retry rules](usage.md#retries). A cancelled worker interrupts the call. To see which results MASE saved, [inspect the study](usage.md#verify-a-study).

After a spending stop, the returned list includes the completed runs in the request. Replicates that never started remain in the plan. Identify results by condition and replicate.

```python
for result in results:
    print(result.condition, result.replicate, result.status.execution)
```

Set `resumable=True` and supply policies that support [checkpoints](usage.md#pause-and-resume) to continue interrupted runs. Call `run_many` again to reuse completed results and resume eligible attempts. MASE checks that each saved run belongs to its assigned condition and replicate. Completed runs retain their original design. MASE skips the factory for those runs. Use a new study to change an experiment that has already finished. `run_many` returns failed runs for review. The [study rules](analysis.md#studies-and-attempts) explain how to replace a failed attempt.

MASE updates `parallel.json` after a session that started or resumed a run. Check `budget_exhausted` for a spending stop and `account_unavailable` for a funding failure. The report lists requests, retries, peak concurrency and time waiting for a slot. A retry can follow an attempt that stopped before dispatch. Token counts also use pool slots. The cost includes earlier attempts and simulated costs.

## Decide what makes a run valid

Set the inclusion criteria before collecting data.

- Specify which participants must complete their turns and how to handle [unknown outcomes](usage.md#unknown-requests).
- Decide whether a refused action counts as an attempt, a reason to exclude the run or both.
- Decide whether to include runs that reach a spending limit (`budget_exhausted`) or time limit (`wall_limit`).

Report the decision in the scorer’s `validity` field. A completed run can include failed turns. For required answers, declare [due rounds](concepts.md#12-ending-scoring-and-evidence) and check `tables/due.csv` for missed writes. Set the [attempt limit and replacement rules](analysis.md#studies-and-attempts) before the study.

For an action that requires prior information, check the order of the events. This example compares an answer with the event that wrote the question.

```python
from mase import RunTables

def answered_after_question(tables: RunTables) -> bool:
    question = next(
        (row for row in tables.records if row.record == "question" and row.version == 1),
        None,
    )
    if question is None:
        return False
    answers = [
        row
        for row in tables.actions
        if row.action == "answer" and row.outcome == "committed"
    ]
    return bool(answers) and all(row.sequence > question.sequence for row in answers)
```

A later sequence shows the order in which MASE applied the actions. To show that the participant received the question first, also find its delivery in `deliveries.csv`. Define how repeated answers and unsolicited messages affect validity. A claimed source in message text needs separate evidence if the study requires verified provenance.

When a project requires an answer format, declare it in the world. Give the answer record a [content schema](concepts.md#3-resources) with `value_schema`. Or use a custom action with closed argument fields, and give its named right on the record. The world then refuses any other form. Copy artifact names from the results of applied creation actions. Let the scorer check that references identify the intended created resources.

For recovery experiments, follow the [pause and resume checks](usage.md#pause-and-resume).

## Read the evidence before the numbers

Before comparing models, use [`mase compare`](analysis.md#compare-run-designs) to check which settings differ. Review differences in memory, reasoning effort and output limits against the declared conditions.

Read a sample of transcripts, or open runs with [`mase view`](analysis.md#view-a-run), before computing measures. Check supplied facts, offered tools, returned calls, and refusal reasons. Check for unintended disclosures in instructions and resource names. [Concepts](concepts.md#what-mase-does-not-show) states the limits of these observations.
