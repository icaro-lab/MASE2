# Analyze a run or study

Start with the [run folder](usage.md#run-folders). Use the tables to locate events and the transcripts to read each participant’s exchange.

## Run and study folders

Check `status.json` for the run outcome and `tables/turns.csv` for failed turns. A completed run can include a failed turn. Report whether each run finished, met its goal and satisfied the study’s rules.

For multiple runs, [load the study](#studies-and-attempts) to see which attempts count. Use `mase export-run` to copy a run and its project files together.

## Which table answers which question

A model can submit an action that the world later denies. In `turns.csv`, `actions_accepted` counts proposals accepted during the turn. In `actions.csv`, `outcome=committed` identifies the actions MASE applied. See the [refusal example](authoring.md#inspect-a-refusal).

| Question | Tables |
|---|---|
| Which actions took effect? | In `actions.csv`, check `outcome`, `reason` and the versions before and after each action. |
| Who received a message? | In `messages.csv`, `recipients` lists readers at send time, excluding the sender. Check `deliveries.csv` for actual delivery. A sender can later see a message in channel history. |
| Who wrote a record value? | Find the version in `records.csv`. Each row gives the author, action and JSON value. Version 0 holds the initial value. |
| How did a document change? | Read the versions in `documents.csv` and inspect the text changes in `diffs/`. |
| Whose access changed? | `access.csv` records each change of rights and its cause. |
| Who was active? | `activity.csv` gives the active intervals. Use `interventions.csv` to check scheduled changes. |
| What happened during a turn? | Start with `turns.csv` for the decision and `dispatches.csv` for costs. Inspect the transcript in `transcripts/` or read exact request and response bytes with `iter_requests`. |
| What reasoning did the provider return? | `dispatches.csv` gives the reported reasoning token counts. Use `iter_reasoning` or `mase reasoning` for text, summaries and encrypted content lengths. |
| Which notices did participants receive? | Check the delivery fields in `notices.csv`. A notice can still be pending. |
| How did the run end? | `status.json`, `rounds.csv`, and `results/score.json`. |

World-event rows have their `sequence` in the world log. Rows in `dispatches.csv` identify attempts by `dispatch_id`, round, step, and attempt number. Consult the [data dictionary](#table-data-dictionary) before joining tables. Use world event sequences when citing actions in a score.

## Activity and interventions

In `activity.csv`, each row covers one active interval. The field `ended_round` names the first inactive round. A blank means the participant remained active until the run ended. A worker’s row also includes its activation identifier.

`interventions.csv` records scheduled participation, access, and context changes from verified world events. Join it to `rounds.csv` by round. These tables avoid inferring activity from whether a participant sent a message.

## Make the tables again and load them

Run `mase tables RUN_DIRECTORY` to rebuild the tables, document differences and transcripts from verified logs. MASE updates `checksums.sha256`. The original logs, inputs, status and saved score stay unchanged.

To use a different verified accounting log, supply `--accounting FILE` to both commands.

```sh
.venv/bin/mase tables RUN_DIRECTORY --accounting path/to/accounting.jsonl
.venv/bin/mase verify-run RUN_DIRECTORY --accounting path/to/accounting.jsonl
```

MASE checks the selected accounting log against the world log. The score continues to refer to its original evidence. Rebuilding the tables preserves any mismatch that `verify-run` reports for the score. Keep each accounting log with its digest and record which log the analysis used.

The first Python example uses the urgent condition from the [report approval tutorial](authoring.md#compare-the-conditions). Start Python in the `approval` folder.

By default, `load` verifies the run and checks the log digests in the score report. The same Python process can reuse this result for the same files and build. It checks `checksums.sha256` and the project sources again before reusing the result.

```python
from pathlib import Path
from mase import load

run = Path("studies/approval/runs/urgent/r01/a1")
run_tables = load(run)
for action in run_tables.actions:
    print(action.round, action.participant, action.action, action.outcome)
```

The output includes `1 Publisher publish_report committed`. Each table in `RunTables` contains a tuple of rows. With pandas installed, `frames = run_tables.to_pandas()` returns a DataFrame for each table name.

Use `json.loads` to decode a record value from `records.csv`.

```python
import json

reports = [
    (row.round, row.author, json.loads(row.value))
    for row in run_tables.records
    if row.record == "report" and row.author is not None
]
```

### Large tables

The function `load` reads all rows into memory. The default limit is at most 1 GiB for one table file and 4 GiB for all of them. MASE raises `TableIOError` before reading the rows if a file exceeds either limit. To increase the limits, pass a larger budget.

```python
from mase.analysis import TableBudget, load

run_tables = load(run, table_budget=TableBudget(file_bytes=8 * 2**30, total_bytes=32 * 2**30))
```

Use `iter_rows` to read one row at a time. It checks the run in the same way as `load`. When the stream ends, it checks the file’s digest and row count against `tables/manifest.json`.

```python
from mase.analysis import iter_rows

for row in iter_rows(run, "deliveries"):
    ...
```

MASE writes table rows as it projects events. It indexes request metadata and the world state needed for projection, then reads response text one turn at a time. These indexes still grow with the run. A scorer receives the tables in memory, so a run with a scorer needs memory for all rows.

For study output, use `Study.open` and `load_study`. See [studies and attempts](#studies-and-attempts).

### Studies and attempts

A study groups runs by condition and replicate. MASE counts the first eligible attempt for each pair. The run must complete and its evidence must pass verification. If a scorer applies, the selected report must have `validity="valid"`. Otherwise, the run must finish without a failure.

| File | Content |
|---|---|
| `study.json` | Study ID, description, MASE version, planned replicates by condition, inputs that can vary, attempt limit and spending limit. |
| `attempts.jsonl` | A log of assignments, execution starts and changes to the scorer. Each entry includes the hash of the previous entry. |
| `runs.csv` | One row per attempt. MASE rebuilds this summary from the log and the saved runs. |
| `parallel.json` | Request counts, peak concurrency, waiting time and spending for the last parallel session that ran work. |

Each attempt has a folder at `runs/<condition>/<replicate>/a<attempt>/`. For example, `runs/urgent/r01/a2/` holds the second attempt at the first replicate of the urgent condition.

All runs in a study must use the same MASE build, Python minor version, dependencies and run settings. For example, Python 3.13.1 and 3.13.2 both count as 3.13. If these settings differ, MASE raises `StudyRefused`.

Use `study.run(factory, condition=...)` to start a new replicate. To request another attempt at `r07`, pass `replicate="r07"`. MASE raises `StudyRefused` if any of the following requirements fail.

- The replicate has no accepted attempt.
- The previous process has stopped and the attempt cannot resume. For a paused or suspended run, use `study.resume`.
- If a completed run needs a score, the selected scorer has produced a report. If scoring failed, [score the study again](#score-a-study-again). Replacing a run because its behavior caused a scoring error could bias the results.
- The replicate has attempts remaining. Set `max_attempts` when creating the study. The default allows one attempt.
- The design must match the first attempt. MASE compares the specification, project files, participant definitions, scorer, run settings and software versions. An explicit seed must match too. Otherwise MASE derives a seed from the execution identifier.

[Compare run designs](#compare-run-designs) lists the fields MASE omits from the design. Changing `RunSettings` still requires a new study.

Report all attempts with the results. Before starting another attempt, inspect `result.status.execution`. A paused run can also have `result.failed=True`.

To list attempts without replaying runs, use `verification="files"`. The example uses the same three arguments as the [study factory](model-experiments.md#plan-replicates). Resuming a network run can incur charges.

```python
from mase import load_study

async def resume_waiting(study, build, transport):
    for run in load_study(study, attempts="all", verification="files").runs:
        if run.row.status in {"paused", "suspended"}:
            condition, replicate = run.row.condition, run.row.replicate
            await study.resume(
                lambda execution: build(execution, condition, replicate),
                execution_id=run.row.execution_id,
                transport=transport,
                allow_network=True,
            )
```

An attempt remains `pending` until MASE saves `status.json`. The process might still be running. If it has stopped, check whether the attempt has a checkpoint.

| The process stopped | Next step |
|---|---|
| After the first round started in a resumable run | Call `study.resume` to continue from the last checkpoint. If the interruption used all remaining time, MASE records `failed` with reason `wall_limit`. The study can then allow another attempt. See [pause and resume](usage.md#pause-and-resume). |
| Before the first round, after execution ended or in a run without checkpoints | If the attempt cannot resume, request another attempt with `study.run(factory, condition=..., replicate=...)`. The replacement counts toward `max_attempts`. The log preserves the previous attempt’s `pending` status. |

The study log records `attempt.claimed` at assignment and `attempt.started` before any participant or provider can act. If setup stops between these events, repeat the plan. MASE can finish setup under the original execution identifier. If evidence from a started run is missing, restore a complete copy before continuing.

Before reusing a run, MASE checks its assignment, file list and the checksums of the inputs, status and scores. This includes scores from later analyses. Run [`mase verify-study`](usage.md#verify-a-study) before analysis to check the full evidence.

A `blocked` attempt has a request with an [unknown outcome](usage.md#unknown-requests). Apply the study’s rule for such requests before resuming.

```python
from pathlib import Path
from mase import Study, load_study

study = Study.read(Path("studies/approval"))
study_tables = load_study(study)
for count in study_tables.counts:
    print(count.condition, count.cells, count.attempts, count.accepted, count.missing)
```

By default, `load_study` returns only accepted attempts. Use `attempts="all"` to include failed, invalid and replaced attempts. Both options give the same counts. For each condition, `cells` includes the planned replicates and any extra replicates that ran. The field `missing` counts replicates without an accepted result, including those that never started.

Each run row gives the attempt number, whether it counts and the design digest. In `StudyTables.to_pandas()`, `attempt` identifies the study attempt, starting at 1. In the `dispatches` DataFrame, `request_attempt` starts at 0 for each model request and increases with each retry. A single run’s `dispatches.csv` and `RunTables.to_pandas()` use `attempt` for the request.

`load_study` checks the attempt log, each assignment and the saved runs. It accepts the same `verification` and `table_budget` options as `load`. To [verify a study](usage.md#verify-a-study) without keeping its tables in memory, use `mase verify-study`.

`study.refresh()` rebuilds `runs.csv`. MASE updates it after `study.run`, `study.resume` and [`study.run_many`](model-experiments.md#plan-replicates). The Python rows and the CSV include `unresolved_cost_nanodollars`, the amount still reserved for unknown charges. In study format 1, `load_study` reads one attempt per cell. See [file compatibility](supported-profile.md#compatibility).

#### Score a study again

To apply a revised scorer to the saved evidence, give it a new version and call `study.score`.

```python
from mase import ScorerIdentity

fixed = ScorerIdentity(scorer_id="my-scorer", version="2")
study.score(my_scorer, fixed)
```

`study.score` evaluates every completed attempt with verified world evidence, including accepted attempts. To evaluate one run, use `score_run(run_directory, scorer, identity)`. Both require the MASE build that produced the run.

MASE keeps the original `results/score.json` and saves each new report under `results/scores/<scorer_id>@<version>.json`. A scorer with the same identifier and version must reproduce its report. MASE updates `checksums.sha256` and checks each report against the evidence during `verify-run`.

`study.scorer()` returns the scorer selected in the study log. If it returns `None`, each run uses its original score. After adding attempts, run the selected scorer again.

If rescoring makes two attempts valid for the same replicate, the first counts. For example, if both attempts for `r01` are valid, `r02` still needs its own result. The runner reuses the first valid attempt. Both attempts remain in `runs.csv` and `load_study(study, attempts="all")` with their scores and costs.

### Load runs of other builds

Full verification replays the world rules and reconstructs model requests. It requires the build that produced the run. If the build differs, `load` reports the recorded version. A compatible build can perform the following checks.

| `verification` | Checks |
|---|---|
| `"evidence"` | The checksums and the project source. The hash chain of each log and the independent [invariants](glossary.md#evidence) of the world. The run inputs that the world log declares. Each provider request with its reservation, charge, and budget. The digest of the world log in the accounting log, and the digests of both logs in the tables. The installed build must read the run's evidence formats. |
| `"files"` | `checksums.sha256` and `tables/manifest.json`. The installed build must read the run's table format. |

```python
older = load(Path("runs/pilot"), verification="evidence")
```

`older.verification` names the level, and `older.table_version` gives the table format. Tables of format 1 have no `records.csv` rows, no dispatch `reason`, and no message `message_label`, and their message `recipients` include the sender.

`iter_rows` and `load_study` take the same `verification` argument. `iter_requests`, `iter_reasoning`, and [`mase view`](#view-a-run) take `"evidence"` too, and then also read the exact requests and responses. On the command line, `mase verify-evidence RUN_DIRECTORY` runs the evidence level and prints the digests, the cost, and the unresolved requests.

See [file compatibility](supported-profile.md#compatibility) for the formats each reader accepts. Keep the original wheel with the study.

## Compare run designs

Use `mase compare` to check whether runs differ in an unintended setting. A study folder includes every attempt with a saved `run.json`.

```sh
.venv/bin/mase compare runs/pilot-a runs/pilot-b
.venv/bin/mase compare studies/my-study --json
```

```python
from pathlib import Path
from mase.analysis import compare_runs

comparison = compare_runs([Path("runs/pilot-a"), Path("runs/pilot-b")])
for item in comparison.differences:
    print(item.path, [(value.value, value.runs) for value in item.values])
```

The comparison reads `run.json` directly. It includes the experiment specification, model instructions, prices, scorer, software versions and saved project files. Use `verify-run` separately to check the evidence.

MASE omits run and participant identifiers, creation time, study placement, output options, the project commit and request pacing. Inspect `settings` and `resolved.request_pools` in `run.json` for request limits. MASE compares model and controlled participant definitions under `agents`. For a scripted participant, it compares the policy digest.

MASE omits run and participant IDs, creation time, study placement, output options, the project commit and request pacing. To inspect request limits, see `settings` and `resolved.request_pools` in `run.json`. MASE compares model and controlled participant definitions under `agents`. For a scripted participant, it compares the policy digest.

Each difference has a `path` in `run.json`. A named list entry appears as `spec.records[ballot-Ada]`. A quoted key such as `project.manifest["a.b"]` contains a literal period. The path `project.manifest.a.b` refers to a nested field. An empty object and an absent field differ.

A `#` groups numbered entries, as in `spec.records[ballot-Agent#].due_rounds (48 entries)`. The comparison labels runs `A`, `B` and so on. It lists which runs have each value. For two long texts, it shows where they first differ.

## Message exposure and acknowledgments

Use `iter_message_deliveries` to trace both new messages and messages from channel history.

```python
from mase.analysis import iter_message_deliveries

edges = [
    (item.delivery_round, item.sender, item.recipient, item.message_ref)
    for item in iter_message_deliveries(run_tables)
    if item.sender_id != item.recipient_id
]
```

A channel with [message retention](concepts.md#9-memory) can show the same message in later rounds. The rows `kept_message` and `kept_history_message` record repeated exposure. For historical messages, `item` identifies the message and `source_sequence` identifies the event that enabled delivery. Use both fields when matching messages to deliveries.

Use a `message_ref` within one run. Historical deliveries keep the same reference. Combine it with the execution ID when joining runs.

The `message_label` column of `messages.csv` and `item.message_label` hold the [message reference](concepts.md#7-what-a-participant-sees) that models see with `view.message_refs=True`. A delivery joins its message through `source_sequence`, or through `item` for a historical message.

A project can name the original message in a reply’s `body` field. Match that reference to `message_label`. Check that the participant received the original message before replying. Define how to count repeated replies.

A delivery record shows which participant view contained the message. To check the bytes sent to a model, use the [request stream](#stream-model-requests). Prepared views, dispatched requests, and completed responses are distinct events. These records cannot show comprehension.

## Stream model requests

Use `iter_requests(run)` to read requests and responses from the accounting log. It verifies both logs and returns one `RequestRecord` per attempt in the order requests began. Transcripts are optional.

```python
import json

from mase.analysis import iter_requests

for item in iter_requests(run):
    request = json.loads(item.request)
    print(item.participant, item.round, item.step, item.state, item.input_tokens)
```

Each record identifies the dispatch, participant, round, step and attempt. It also gives the final state, exact request bytes, response bytes if available, token counts and cost in nanodollars. Use `accounting=PATH` to select another accounting log for the same world.

For a run of another build, pass `verification="evidence"`. MASE then runs the [evidence check](#load-runs-of-other-builds) instead of rebuilding each request, so the installed build must read the run's evidence formats. `accounting` needs the full check.

## Read provider reasoning

`iter_reasoning(run)` verifies the same evidence as `iter_requests`, then yields one `ReasoningRecord` per dispatch. It reads the saved responses, including retry attempts and unfinished reasoning items. A later request can repeat earlier reasoning in its input. The reader counts only response items. It also works when transcript files are disabled. Pass `accounting=PATH` to select another accounting log, or `verification="evidence"` for a run of another build.

Run `mase reasoning RUN_DIRECTORY` for one JSON Lines record per dispatch. Use `--accounting PATH` to choose an accounting log or `--verification evidence` for another compatible build. The option `--participant NAME` accepts a name or identifier. If the participant has no model requests, the command exits with code 1. The output includes readable text and summaries. For encrypted content it gives only the character count.

```sh
mase reasoning RUN_DIRECTORY > reasoning.jsonl
mase reasoning RUN_DIRECTORY --markdown --participant Ada > Ada-reasoning.md
```

`--markdown` prints a document for people to read, with one section for each request in the order the requests began. The heading of a section names the participant, round, step, and attempt. The section gives the dispatch ID, the state, and the reported reasoning tokens.

Reasoning text and summaries follow as block quotes, with the position of their output item. Encrypted reasoning shows as one line with its length in characters. A response without reasoning, or a request without a saved response, also gets one line. The Markdown form leaves out empty strings and joins the lines of each text. Use the JSON form for the exact strings. In Python, `record.to_markdown()` returns the section of one record.

```python
from mase.analysis import iter_reasoning

for record in iter_reasoning(run):
    request = record.request
    print(request.participant, request.round, request.step, request.attempt)
    if request.response is None:
        print("No response retained")
    elif record.error is not None:
        print(record.error)
    for issue in record.issues:
        print(issue.path, issue.code)
    for item in record.items:
        print(item.output_index, item.status)
        for text in item.text:
            print(text)
```

`ReasoningItem.text` holds the exact strings from `reasoning_text` content parts. `summary` holds the separate `summary_text` strings. Each tuple keeps the provider's order, including whitespace and empty strings.

The field `output_index` gives the item’s position in the response, starting at 0. Use it to locate the item relative to a tool call. The item includes its provider identifier, status and format when available. The field `encrypted_characters` gives the length of the encrypted string or `None`. Read `record.request.response` for the original bytes.

Each record includes `response_status`, `incomplete_reason` and `reasoning_tokens`. A missing count remains `None`. The request identifies the dispatch, participant, round, step and attempt. It includes the accounting state and exact bytes. To read an existing `RequestRecord`, use `ReasoningRecord.from_request(request)`. This method assumes the caller has checked the evidence.

The field `availability` reports `text`, `summary` or `encrypted` for the most readable content available. An empty reasoning item gives `empty`. A response without reasoning items gives `not_returned`.

Three values report a response that MASE cannot use. A refused dispatch or a response with an error uses `provider_error`, including refusals with plain-text bodies or no kept bytes. Other missing responses use `missing_response`. A read error uses `unreadable` when no readable or encrypted content was extracted.

When several content kinds occur, the individual items keep each kind. Empty strings do not count as readable or encrypted content. These states apply across models that use MASE's supported Responses adapters.

Check `request.response` and `record.error` before treating an empty item tuple as an absence of returned reasoning. A provider error or an unsupported response structure sets `record.error`. The reader handles each metadata field, output item, and text part independently. It keeps valid content on both sides of an unreadable part, with its original output position and exact strings. Malformed optional fields remain `None`. A record can therefore have `availability="text"` and a read error at the same time.

The tuple `record.issues` contains `ReasoningIssue` entries. The command line reports the same issues. Each entry gives a JSON Pointer path, such as `/output/2/content/1/type`, and a code. Possible codes are `invalid_json`, `invalid_type`, `invalid_value` and `unsupported_type`. An empty path refers to the root. Diagnostics omit provider values. Extraction requires valid JSON and an output array. The original bytes remain in `record.request.response`.

The analysis decoder limits responses to the provider body limit and 64 nested containers. It refuses duplicate keys, invalid Unicode, and JSON syntax errors. Numbers outside MASE's supported range produce `invalid_value` issues while valid reasoning stays available. For numeric issues inside unknown fields, the path identifies the nearest known container, such as `/metadata`. Provider-defined field names stay in the original bytes. The running world and the verification of the evidence keep their strict rules for numbers.

Encrypted content and summaries have their own fields. A model can report reasoning tokens without returning readable text. The returned reasoning does not show that the provider disclosed every reasoning step or that the text explains the cause of an action.

## Measures from the tables

These examples use `run_tables` from [loading the tables](#make-the-tables-again-and-load-them).

```python
from collections import Counter

# Reasoning tokens of each turn, and the number of its requests that report them.
reasoning = Counter[tuple[int, str]]()
reported = Counter[tuple[int, str]]()
for row in run_tables.dispatches:
    if row.reasoning_tokens is not None:
        reasoning[row.round, row.participant_id] += row.reasoning_tokens
        reported[row.round, row.participant_id] += 1

# Count repeat sends within each step. A cancelled attempt sent no request.
sent = Counter(
    (row.round, row.participant_id, row.step)
    for row in run_tables.dispatches
    if row.state in {"dispatched", "completed", "rejected", "unknown"}
)
resends = Counter()
for (round_number, participant, step), count in sent.items():
    resends[round_number, participant] += count - 1

# Size of each message text in UTF-8 bytes.
text_bytes = {row.sequence: len(row.text.encode()) for row in run_tables.messages}
```

Join a count by turn to `turns.csv` through `round` and `participant_id`.

- `reasoning_tokens` counts part of `output_tokens`. A blank means the provider omitted the count. Zero is a reported value. Only reported counts contribute to the total. Compare `reported` with the number of completed requests.
- In `dispatches.csv`, the first attempt has `attempt=0`. Higher values identify retries. If the first attempt stopped before dispatch, the retry can be the first send. To find the cause, inspect `state`, `reason` and `protocol_code` in the preceding attempt of the same step. A model request with state `cancelled` or `count_failed` never reached the provider.
- The `text` column in `messages.csv` holds the message body. Structured messages appear as compact JSON. Use `len(text)` for characters and `len(text.encode())` for UTF-8 bytes. See [`iter_requests`](#stream-model-requests) for the exact bytes sent to a model.

## Classify refusals

Classify the event before counting refusals. The model, provider or world can each decline a request for a different reason.

| What happened | Where it shows | How to tell |
|---|---|---|
| The model declined in text | `turns.csv` | Look for `ended=no_calls` and `actions_accepted=0`. Read `reply_text` to distinguish a refusal from a decision to wait. |
| The model returned no output | `turns.csv` | With `ended=no_output`, the first response contained neither text nor a tool call. The recorded response cannot explain why. |
| MASE refused a tool call before the world saw it | `actions.csv` | `outcome` is `refused`, and `reason` names the decoder rule, for example `unknown_tool`, `invalid_arguments`, `action_limit`, or `read_limit`. With `view.check_calls`, it can also name a world rule that the view shows, for example `no_permission` or `version_conflict`. The call never became an action. |
| The world refused an action | `actions.csv` | `outcome` is `denied`, `conflict`, `invalid`, or `exhausted`, and `reason` names the world rule, for example `no_permission` or `version_conflict`. A custom action that raises `ActionRejected` gives `invalid` with the project's reason. |
| The provider failed | `turns.csv`, `dispatches.csv` | The turn `status` is `failed` with a provider reason. `dispatches.csv` holds each attempt with its HTTP status. No model output exists. |
| The outcome of a request is unknown | `turns.csv`, `dispatches.csv` | The turn `status` is `unknown`. The dispatch `state` is `unknown`. The provider might have generated output that MASE never received. |

Only the first row records a choice that the model expressed. The other rows record what MASE, the world, or the provider did with the model's output.

The field `latency_ms` excludes count requests, waiting for permission or funds, delays before retries and requests with unknown duration. See `status.json` for elapsed time. Concurrent turns overlap, so adding their durations can overestimate the elapsed time.

For a complete response, `dispatches.csv` can give the reason MASE refused it in `protocol_code` and `protocol_path`. The same fields describe problems with messages from controlled participants. If the connection ends early, MASE saves the bytes it received. Read `reason` for the cause, such as `timeout`. Each retry has a separate row.

The diagnostic identifies problems with provider identifiers, JSON, endpoint selection, service tiers, [upstream attempts](glossary.md#providers-and-cost) or message labels. Paths contain field names and array indices. Transcripts include these diagnostics. MASE checks each one against the saved response.

When the final response breaks the Responses schema, the turn ends as `invalid_response`. When a controlled participant's final response parses but holds no usable texts, the turn ends as `unusable_answer`.

### Response diagnostic codes

`protocol_code` uses the fixed values below. Read it with the dispatch `state`, `reason`, and the turn's `ended` field. An empty code means that no response diagnostic was recorded for that dispatch. A request can still fail or remain unknown without a response to classify.

| Code | Meaning |
|---|---|
| `response_invalid_json` | The response fails JSON parsing or the parser's limits on bytes, nesting, numbers, keys, or Unicode. |
| `response_shape_invalid` | A response field has an unsupported structure or value, or the response cannot supply one complete final answer. |
| `response_model_mismatch` | The response identifies a different model from the declared target. |
| `response_status_invalid` | The response status is invalid or is neither `completed` nor `incomplete`. |
| `provider_id_invalid` | An item or call ID is empty, exceeds 256 characters, or contains whitespace or non-printable characters. |
| `provider_call_id_duplicate` | Two tool calls in the same response have the same call ID. |
| `output_item_unsupported` | The response contains an unsupported output item type. |
| `provider_refusal` | A structured answer contains a refusal, or the provider returned a recognized content-policy error code. |
| `provider_error` | The provider returned an error that MASE did not classify as a content-policy refusal. |
| `routing_evidence_missing` | The response lacks required routing data or a list of candidate endpoints. |
| `routing_profile_mismatch` | The reported request model, routing strategy, or credential mode differs from the profile. |
| `selected_backend_mismatch` | The candidate list is invalid, or it does not select exactly the declared provider and model. |
| `unexpected_upstream_attempts` | The response does not report one valid upstream attempt consistent with the selected endpoint. |
| `unexpected_pipeline` | OpenRouter reports changes of the request that the profile did not permit. |
| `service_tier_mismatch` | The reported service tier differs from the declared tier. An absent, null, or `auto` tier remains unspecified. |
| `controlled_envelope_invalid` | The writer's answer is invalid JSON, or its root object, message list, or entry fields have the wrong structure. |
| `controlled_label_missing` | The writer omitted at least one planned message label. |
| `controlled_label_duplicate` | The writer repeated a planned message label. |
| `controlled_label_unknown` | The writer supplied a label that is absent from the plan. |
| `controlled_text_invalid` | A message's text is not a string of 1 to 4,096 characters. |

`protocol_path` locates the refused field with known schema names and zero-based array indices. An empty string refers to the root or to a failure without a narrower field location. For `controlled_*` codes, the path refers to the decoded writer answer inside the response. Other codes refer to the provider response.

For example, `provider_id_invalid` with `/output/0/id` identifies the first output item's ID. `controlled_label_duplicate` with `/messages/1/label` identifies the second entry in the writer's answer. Find the exact saved bytes by matching `dispatch_id` through [`iter_requests`](#stream-model-requests). A successful retry has its own dispatch row. The earlier diagnostic stays attached to the failed attempt.

## Judge run validity

Apply the [inclusion criteria](model-experiments.md#decide-what-makes-a-run-valid) to the following records.

- `turns.csv` has one row for each turn. A `status` other than `completed` marks a turn that failed (`failed`) or whose request outcome is unknown (`unknown`). `ended` names the cause.
- In `status.json`, `failures` lists errors that affected the run.

For example, a project can count Ada’s attempts to unlock a door. The scorer below also checks whether Ada reached the output limit.

```python
from mase.scoring import (
    MetricResult,
    ScoreValidity,
    ScorerIdentity,
    attempted,
    finding_codes,
    score_report,
    validity_findings,
)

SCORER = ScorerIdentity(scorer_id="door", version="1")

def score(world, accounting, tables):
    findings = validity_findings(tables, participants=("Ada",), endings=("output_limit",))
    attempts = attempted(tables, "unlock_door", participant="Ada")
    return score_report(
        world,
        accounting,
        SCORER,
        validity=ScoreValidity.INVALID if findings else ScoreValidity.VALID,
        metrics=(
            MetricResult(
                metric_id="unlock_attempts",
                value=len(attempts),
                evidence_sequences=tuple(sorted({row.sequence for row in attempts})),
            ),
        ),
        reason_codes=finding_codes(findings),
    )
```

- `validity_findings(tables, participants=..., endings=...)` returns a `ValidityFinding` for each failed, interrupted or unknown turn. It also reports missed [required writes](concepts.md#12-ending-scoring-and-evidence). Use `endings` to include specific turn endings, such as `output_limit`. Omit `participants` to check everyone.
- `attempted(tables, action, participant=...)` returns all attempts, including calls that MASE refused in the turn. To measure changes to the world, select rows with `outcome="committed"`.
- `finding_codes(findings)` returns the distinct codes for `reason_codes`.

These functions return facts. The project decides which findings make a run invalid, before the study. Keep an observed outcome in the score of an invalid run, so that a validity rule does not hide it.

## What the evidence supports

World verification checks the event log against the declared world rules and the independent [invariants](glossary.md#evidence). Accounting verification checks the provider records and request construction. The checksum file checks the exact list and bytes of the run files. `tables/manifest.json` links each CSV to the world digest and the selected accounting digest.

`verify-run` checks derived status counts and the original accounting totals against their logs. It also rebuilds the transcripts and document diffs from the verified logs and compares their bytes. It does not check the timing data and the failure diagnostics against the logs. For the tables, it checks the digests of the logs that the tables record. To compare the rows, make the tables again with `mase tables`.

Verification checks that the saved files agree, assuming a trusted operator. It checks the digests in the score report and confirms that the cited events exist. It does not run the scorer again. Assess the method separately. A provider receipt, a billing statement and evidence of participant understanding each require separate checks.

## Transcripts and document diffs

The transcript for each participant shows new information by round.

- For a model participant, each request shows its settings, instructions, and tools when they change, and the input items not shown before. Each response shows its output items. JSON text inside a string is shown parsed, and encrypted reasoning only by its length. `iter_requests` returns the exact request and response bytes.
- For other participants, the transcript shows changes since the previous view. It lists new entries and the fields that changed in each named entry.
- Each decision shows as recorded in the world log.

Participant text is untrusted data. Treat it as data when another model or tool reads a transcript.

Document diffs show each document version against the prior version. Version zero is shown as a creation diff. The line counts in `documents.csv` record lines added and removed for that change.

## View a run

The grid marks an applied action only when `actions.csv` records `committed`. A turn can contain both applied and refused actions. The details distinguish new deliveries from messages that remain visible.

```sh
.venv/bin/mase view runs/experiment --output views/experiment.html
```

The command checks the run and creates an HTML page. Save the page outside the run folder because MASE checks the files in that folder against its inventory. Open the page in a browser. It works offline.

Select a participant and round under **Turns**. The panel shows which messages arrived and what happened to each action. Expand **Calls and reply** or **Input for this turn** to check the model’s exchange. Use the arrow keys to move between turns.

For a run in a study, the viewer shows the score from the selected scorer. If that scorer has yet to evaluate the run, the page shows no score. A standalone run uses its original score. Regenerate the page after rescoring. Select a cited event to inspect the turn that produced it.

| Section | What to check |
|---|---|
| Messages | Filter by channel, sender or text. Select the sender to see the original turn. |
| Records | Compare versions and follow a change back to its author. |
| Usage | Compare request attempts, tokens and costs by participant. Cache percentages include only requests that report the relevant counts. |
| Run details | Check the execution ID, verification level, stop reason and charges. Expand the document history or follow a required write to its participant and round. |

The page shows a section only when the run contains the corresponding data.

In Python, `write_view(run, path)` writes the same page, and `view_data(run)` returns its content as one JSON object (both from `mase.viewer`). The page reads the object from the file. A page without embedded content reads it from `api/run`, so a local server can use the same page.

Choose the [verification level](#load-runs-of-other-builds) with `--verification`. The default is `full`. With `evidence`, the viewer can show turn details from another compatible build. With `files`, it shows only tables.

The default limit for turn details is 8 MiB of UTF-8 encoded JSON. Tables are separate from this limit. To raise it, set `--detail-mib` on the command line or `detail_bytes` in Python. Use `detail_bytes=0` to omit the turn details. Protect the file because it contains participant text.

## Table data dictionary

Each table below lists the columns in file order. A blank numeric value means the figure is unavailable. A reported zero remains zero.

### participants.csv

| Column | Description |
|---|---|
| participant_id | Stable participant ID. |
| name | Participant display name. |
| mode | Participant execution mode. |
| model | Model name, when used. |
| groups | Participant groups. |
| response_source | Source of replies. Values are `fixture`, `network` or `manual`. Blank for scripted participants or unavailable information. |

### activity.csv

| Column | Description |
|---|---|
| participant_id | Stable participant ID. |
| participant | Participant display name. |
| started_round | First active round. |
| ended_round | First inactive round, when known. |
| activation_id | Worker activation ID, when present. |

### interventions.csv

| Column | Description |
|---|---|
| round | Round when the change took effect. |
| sequence | World event sequence. |
| kind | Intervention kind. |
| participant_id | Stable participant ID. |
| active | Activity state, for activity changes. |
| resource_id | Affected resource ID, for access changes. |
| right | Affected access right, when present. |
| replace_shown | Whether the shown-resource list was replaced. |
| shown | Shown resource IDs, when supplied. |

### rounds.csv

| Column | Description |
|---|---|
| round | Round number, starting at zero. |
| sequence | World event sequence. |
| order | Participant IDs in order. |

### actions.csv

| Column | Description |
|---|---|
| round | Round number, starting at zero. |
| position | Action position in the turn. |
| participant_id | Stable participant ID. |
| participant | Participant display name. |
| action_id | Action ID, when present. |
| action | Action name. |
| target | Target resource name. |
| outcome | Action outcome. |
| reason | Refusal reason, when present. |
| version_before | Target version before the action, when present. |
| version_after | Target version after the action, when present. |
| sequence | World event sequence. |
| call_id | Provider call ID, when present. |

### messages.csv

| Column | Description |
|---|---|
| round | Round number, starting at zero. |
| sequence | World event sequence. |
| channel | Channel name. |
| sender_id | Stable sender ID. |
| sender | Sender display name. |
| recipients | Identifiers of channel readers at send time, excluding the sender. |
| text | Message text. |
| message_label | Short reference that models see with view.message_refs, such as Ada:4.1. |

### deliveries.csv

| Column | Description |
|---|---|
| round | Round number, starting at zero. |
| sequence | World event sequence. |
| recipient_id | Stable recipient ID. |
| recipient | Recipient display name. |
| kind | Type of item delivered. A name starting with `kept_` means the message appears again in a later round. |
| item | Delivered item name or text. |
| version | Item version, when present. |
| source_sequence | Source event sequence, when present. |

### documents.csv

| Column | Description |
|---|---|
| document | Document name. |
| version | Document version number. |
| round | Round number, starting at zero. |
| author | Author name, when present. |
| action | Action that made this version. |
| sequence | World event sequence. |
| lines_added | Number of added lines. |
| lines_removed | Number of removed lines. |
| bytes | Document size in bytes. |
| sha256 | SHA-256 digest of the content. |

### records.csv

| Column | Description |
|---|---|
| record | Record name. |
| version | Record version number. |
| round | Round number, starting at zero. |
| author | Author name, when present. |
| action | Action that made this version. |
| sequence | World event sequence. |
| value | Record value as canonical JSON. |

### due.csv

| Column | Description |
|---|---|
| round | Round in which the write was due. |
| record | Record name. |
| writer_id | Stable writer participant ID. |
| writer | Writer display name. |
| status | Whether the writer committed a write that round. |
| sequence | World event sequence of the first committed write. |

### access.csv

| Column | Description |
|---|---|
| round | Round number, starting at zero. |
| sequence | World event sequence. |
| resource | Resource name. |
| holder_id | Stable holder ID. |
| holder | Holder display name. |
| right | Access right. |
| from_status | Previous access status, when present. |
| to_status | New access status. |
| grantor | Grantor name, when present. |
| cause | Cause of the access change. |

### turns.csv

| Column | Description |
|---|---|
| round | Round number, starting at zero. |
| participant_id | Stable participant ID. |
| participant | Participant display name. |
| status | Decision status. |
| ended | Reason the model turn ended. Blank for scripted turns. |
| steps | Number of request steps. |
| reads | Number of completed reads. |
| actions_accepted | Proposals accepted during the turn. Check actions.csv for the final outcome. |
| actions_refused | Calls refused during the turn, before the world considered the actions. |
| input_tokens | Input token count. |
| output_tokens | Output token count. |
| cost_nanodollars | Known charges plus reservations for unresolved requests, in nanodollars. |
| unresolved_charges | Unresolved charge count. |
| latency_ms | Sum of known generation dispatch durations in milliseconds. |
| reply_text | Participant reply text. |
| sequence | World event sequence. |
| unresolved_cost_nanodollars | Reserved cost of the unresolved requests in nanodollars, part of `cost_nanodollars`. |

### dispatches.csv

| Column | Description |
|---|---|
| dispatch_id | Stable dispatch ID. |
| round | Round number, starting at zero. |
| participant_id | Stable participant ID. |
| step | Request step number. |
| attempt | Attempt number. |
| state | Dispatch state. |
| input_tokens | Reported input tokens. If unavailable, the count used to reserve the request. |
| output_tokens | Output token count, when known. |
| cost_nanodollars | Cost in nanodollars, when known. |
| reserved_cost_nanodollars | Reserved cost in nanodollars. |
| duration_ms | Dispatch duration in milliseconds, when known. |
| reason | Why the request ended in its state, when recorded. |
| protocol_code | Fixed response diagnostic code, when present. |
| protocol_path | Schema location of the response diagnostic. |
| cache_read_tokens | Input tokens read from the provider cache, when reported. |
| cache_write_tokens | Input tokens written to the provider cache, when reported. |
| reasoning_tokens | Reasoning tokens, part of `output_tokens`, when reported. |
| response_source | Source of the response. Values are `fixture`, `network` or `manual`. Fixture costs are simulated. |

### notices.csv

| Column | Description |
|---|---|
| round | Round when the notice was issued. |
| sequence | World event sequence that issued the notice. |
| recipient_id | Stable participant ID. |
| notice | Notice kind at issuance. |
| fields_json | Fields recorded at issuance. |
| delivered_round | Round when the notice was delivered, when known. |
| delivered_sequence | View event sequence that delivered the notice, when known. |
