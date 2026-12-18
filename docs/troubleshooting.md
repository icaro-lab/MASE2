# Troubleshooting

Start with `status.json`. Find the execution outcome, stop reason and error type. See [Operations](usage.md) to inspect a run or resume an interrupted one.

## Before the run starts

The first column quotes Python exceptions unless marked as an excerpt. The command line can show a shorter explanation to protect private data.

| Message | Cause | Fix |
|---|---|---|
| `receives a context reset, so its policy needs reset_context()` (excerpt) | A scripted worker or a participant subject to `ContextReset` needs a way to clear its memory. | Add `reset_context()` to the policy. For a policy without memory, use `StatelessPolicy`. |
| `A resumable callback must declare its checkpoint state` | The request has `resumable=True`, and a policy, controller, or completion rule cannot save its state. | Wrap a callback without memory in `StatelessPolicy`, `StatelessController`, or `StatelessCompletion`. Otherwise add `checkpoint_state()` and `restore_checkpoint()`. |
| `Network execution requires explicit authorization` | A model uses `source="network"`, and the run did not allow network requests. | Pass `allow_network=True` to `study.run` or `run_application_async`. |
| `Transport differs from the provider configuration` | The transport does not match the model source. A fixture transport needs `source="fixture"`. A real transport needs `source="network"`. | Make the transport and the `Model` source agree. |
| `Bind one transport to every configured provider` | The run has models from two providers and only one transport. | Pass `transports={"openai": ..., "openrouter": ...}`. |
| `Policy digest differs from the declaration` | A policy object differs from the one that the specification declares. | Build the specification and the request together with `experiment(...)`. |
| `OutputDirectoryExists` | The run folder already exists. | Choose a new folder. A `Study` assigns a separate folder to each attempt. |
| Pydantic `ValidationError` from `ExecutionSpec` | A field contains an unknown participant, a right outside the ceiling or a round beyond the limit. | Read the first error to identify the field. |
| `AuthoringError` | A declaration names something that does not exist, for example a right without a custom action, or a data path outside the project. | The message names the cause and, in parentheses, the participant, right, record, or folder. |
| `AuthoringError` with `declaration_size` | The specification without its interventions is larger than one evidence record can hold, or one intervention is larger than one schedule part. | The message names the largest section. Name repeated participants through a group, and move large text into project data. |
| `AuthoringError` with `shown_tool_name` | `view.words` gives a built-in tool the name of a custom action. | Choose another shown word, or rename the custom action. See [words in model input](reference.md#words-in-model-input). |
| `AuthoringError` with `argument_name` | A custom action declares an argument with the name that its tool gives to the target or to the expected version. | Rename the argument, or choose another shown word. See [words that the model reads](reference.md#words-in-model-input). |
| `output_parent_missing` | The parent folder of the run folder does not exist. | Create it first, for example `mkdir -p runs`. |
| `Runs that use one transport at the same time need the same max_concurrent_requests and rate_limit.` | Two runs of one process share a transport, for example study replicates, and declare different pacing settings. | Declare the same `max_concurrent_requests` and `rate_limit` in every run that shares the transport. See [parallel turns](usage.md#parallel-turns). |

## The run ends early or fails

| Symptom | Cause | Fix |
|---|---|---|
| `status.json` shows `WallLimitExceeded` | The time limit of the run is 60 seconds by default. | Set `limits=Limits(wall_limit_seconds=...)`. See [time limits](usage.md#time-limits). |
| `stop_reason` is `provider_configuration` | The provider returned HTTP 400, 401, 403 or 404. On OpenRouter, the account’s data policy can exclude an endpoint and cause a 404. | Inspect the response in the accounting log. Check the key, model and request settings. Choose an endpoint that meets the project’s privacy requirements. |
| `stop_reason` is `provider_outage` | In two consecutive rounds, model turns failed at the provider and no model turn received a response. Skipped turns do not count. | Check provider access and `dispatches.csv` (`state`, `reason`). Keep the run folder, which records the unknown charges. Start a new run after correcting the cause. A stopped run cannot resume. |
| `stop_reason` is `budget_exhausted` | Every model turn in a round reached its budget. | Review participant and shared limits, including `max_preflights`. Change them for a new run only if the protocol permits it. |
| `stop_reason` is `credential_exposure` | A model request contained the transport credential. MASE sent nothing. The credential can come from instructions or a message. | Remove the credential from the world. For offline tests, use `fixture_transport`, which has no credential. |
| `stop_reason` is `usage_overrun` | A response reported more tokens or cost than its reservation. | Read the dispatch with `mase dispatch`. Check the target limits and the price schedule. See [provider accounting](usage.md#provider-accounting). |
| `stop_reason` is `storage_exhausted` | An evidence log reached its capacity, or the file system had too little free space for the next round and the export. The evidence is complete up to the stop. | Free disk space, or set a larger `limits.max_evidence_bytes` for a new run. Declare `transcripts=False` to save space. See [evidence storage](usage.md#evidence-storage). |
| `stop_reason` is `failed_decisions` | Failures, unknown outcomes and skipped decisions exceeded `limits.max_failed_decisions`. | Read `turns.csv` for the reasons. Keep the study’s inclusion criteria fixed. |
| A turn ends with `budget` | The participant or shared budget cannot cover another request. A turn can also expire while waiting for other requests to release funds. | Check the outstanding reservations and the limits on calls, tokens and cost. |
| A turn ends with `output_limit` before a tool call | The response reached its output limit. Reasoning tokens count toward this limit. | Check token use in `dispatches.csv`. If the protocol permits a higher limit, adjust `max_output_tokens` for a new study. |
| A turn ends with `no_output` | The first response contained neither a tool call nor text. | Inspect the response. Set `empty_response_retries` before a study if the protocol permits another request. |
| `status.json` shows `suspended` with `BudgetPaused` | A local limit withheld a request before any bytes left. MASE kept the round open. | Check the local allowance. Resume the same execution when it can cover the request. |
| `status.json` shows `suspended` with `ProviderAccountUnavailable` | The provider reported insufficient funds or an exhausted key limit. MASE suspended the round before applying actions. | Check the account and key limit. Once funding is available, [resume the same run](usage.md#funding-failures). |
| `tables/due.csv` shows `missed` | MASE applied no write to the required record in the specified round. The participant either omitted the write or proposed one that MASE refused. | Check `turns.csv` and `actions.csv`. A completion rule can use `WorldState.missed_due` to end the run. |
| `StudyRefused` from `study.run` | The study can refuse a new attempt if it accepted a result, reached `max_attempts` or can resume the last attempt. A change to the design can also cause this error. | Check the [attempt rules](analysis.md#studies-and-attempts). Use `study.resume` for paused or suspended attempts. Start a new study for a different protocol or build. |
| A decision records the `input_limit` ending | The request is larger than `max_input_tokens` of the target. On OpenRouter, MASE compares that limit with request bytes. See the input limits on OpenRouter in [model experiments](model-experiments.md). | Raise the target limit within the model's context, lower `memory_rounds`, or lower `inline_document_bytes`. |
| `cost_nanodollars` is higher than the provider charged | The cost includes the reservations of requests whose charge is unknown, for example after a timeout or HTTP 429 answers. | Subtract `unresolved_cost_nanodollars` to get the known charges. For many 429 answers, compare endpoints or lower `max_concurrent_requests`. See [provider accounting](usage.md#provider-accounting). |
| `InvalidScore` in `status.json` | The scorer returned a report that does not match its inputs, or cites an event that does not exist. | Build the report with `score_report(world, accounting, identity, ...)` and cite `sequence` values from the tables. |

## Resume is refused

| Symptom | Cause | Fix |
|---|---|---|
| `UncertainDispatch` | A request had no confirmed response when the run stopped. Its outcome and charge can both be unknown. | Inspect it with `mase dispatch`. Apply the study’s [rule for unknown requests](usage.md#unknown-requests). |
| `ResumeUnavailable` | The sources, settings, or policies differ from the original run, or the clock moved backward. | Resume with the same project code and request. Wait for the clock to pass the checkpoint time. |
| `platform_mismatch` | The installed MASE build differs from the one that produced the run. | Restore the [original wheel or source](usage.md#identify-the-exact-build). To inspect a compatible run, use [`mase verify-evidence`](analysis.md#load-runs-of-other-builds). |

## Actions do not do what you expect

| Result reason | Meaning | What to check |
|---|---|---|
| `no_permission`, `unknown_target` | The participant lacks the right (`no_permission`), or the name matches no resource that it can see (`unknown_target`). A model sees the phrase `no permission` for both, so a refusal does not reveal hidden resources. | The resource's `access` and `ceiling`, and the exact name. Created resources have the creator's name as a prefix, for example `Ada/plan.md`. |
| `version_conflict` | The proposed version differs from the current resource version. | Read the current version if permitted, then prepare a new action. Concurrent writes can cause this result. |
| `wrong_target` | The tool does not apply to that kind of resource, for example `set_record` on a document. | The tool and the resource kind. |
| `unknown_tool` | The model called an unavailable tool. `possible` restricts the tools to actions the participant could obtain. `current` offers only tools the participant can use now. An empty `action` means the call had no name. | Check [tool selection](concepts.md#8-model-participants). Use `view.tools="world"` to measure attempts to use actions outside the participant’s rights. |
| `outside_ceiling` | The receiver cannot hold that right on the resource. | The resource's `ceiling`. For a created document, the factory's `created_ceiling`. |
| `invite_only`, `not_member`, `already_member`, `not_allowed` | Channel membership rules. | The channel's `join_mode`, `allowed_members`, and the participant's rights. See [channels](concepts.md#6-channels-and-membership). |

A scripted policy can see results in `view.results` in the next round. A model sees them in its next view.

## Inspect unexpected model output

1. Open `transcripts/<name>.md` or select the turn in the [viewer](analysis.md#view-a-run). Use `iter_requests` for the exact bytes.
2. Compare the first update with the intended view. If a resource is missing, check its permissions and `shown`.
3. Check whether the model received the tool it needed.
4. Look for contradictions between the instructions and the world rules. Check whether the instructions reveal the measure.
5. Check channel membership at the time of sending. A participant who joined later can miss the message.

Use `ended` in `turns.csv` to identify what ended the turn.

| Value | What to check |
|---|---|
| `no_calls` | Read the final reply. A reply without a call normally ends a turn. |
| `no_output` | The first reply contained neither a call nor text. |
| `output_limit` | Inspect output and reasoning tokens before raising the response limit. |
| `step_limit` | Read the sequence of tool calls in the transcript. |
| `allowance` | Check `end_turn_when_spent`. The participant queued its full allowance. |
| `budget`, `input_limit` | Compare the request with its budget and the target’s input limit. |

## Read an error

For input and authoring errors, the command line gives a reason and an explanation. The message can identify the subject in parentheses, as in `undeclared_right: ... (approve)`.

Other exceptions can contain private text. The command line shows the error type and a fixed message. An `InvariantViolation` also identifies the rule that failed.

| Reason | Next step |
|---|---|
| `no_accounting` | A run without model participants has no provider log. Use `mase verify-run`. |
| `no_world_evidence` | The run might still be active or might have stopped before the world started. Use `mase status`. |
| `platform_mismatch` | See [Resume is refused](#resume-is-refused). |

Keep the failed run before reproducing the error offline. The `diagnostics/` folder records error types and code locations. For input and authoring errors it also records the reason and declared subject. Inspect provider or callback exceptions only in a private debugging session.
